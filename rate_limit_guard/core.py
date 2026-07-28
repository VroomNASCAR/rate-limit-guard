"""Cross-process rate limiter with shared-state coordination.

This module provides a generic, provider-agnostic rate limiter that
coordinates multiple processes through a shared state file. It was
extracted from Hermes Agent's NVIDIA NIM and Nous Portal rate guards
and generalized to work with any API provider.

Key features:

1. **Proactive throttle**: ``acquire_slot()`` blocks until the request
   can proceed without hitting the rate limit. Checks (a) active cooldown,
   (b) requests in the trailing window (e.g., 40 req/min), (c) token
   budget per-minute and per-rolling-hour. All state lives in a shared
   file guarded by an ``fcntl`` lock, so concurrent processes serialize
   correctly.

2. **Reactive cooldown**: when the API still returns a 429,
   ``record_rate_limit()`` writes a cooldown that every process waits out
   before resuming. Consecutive 429s **escalate** the cooldown
   exponentially (base × 2^(n-1), capped at ``cooldown_max``), because
   if the base wait didn't refill the quota, the quota is deeper than
   the wait. A single successful request resets the escalation counter.

3. **Interruptible**: ``acquire_slot()`` accepts an ``interrupt_check``
   callback so the caller can abort the wait (e.g., user pressed Ctrl+C).

4. **Graceful degradation**: if the lock or state file is corrupt /
   inaccessible, the guard degrades to unthrottled rather than blocking
   all traffic — it never becomes the reason the API is unreachable.

Typical usage::

    from rate_limit_guard.core import RateLimitGuard

    guard = RateLimitGuard(
        name="my_api",
        state_dir="/var/lib/myapp/rate_limits",
        requests_per_minute=40,
    )

    # Before making an API call:
    guard.acquire_slot()

    try:
        resp = client.post(...)
        if resp.status_code == 429:
            guard.record_rate_limit()
        else:
            guard.clear_rate_limit()
    except RateLimitError:
        guard.record_rate_limit()

For token-aware budgeting (e.g., LLM APIs with input-token quotas)::

    guard = RateLimitGuard(
        name="llm_api",
        state_dir="/var/lib/myapp/rate_limits",
        requests_per_minute=40,
        tokens_per_minute=500_000,
        tokens_per_hour=2_800_000,
    )
    guard.acquire_slot(tokens=estimated_input_tokens)
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import tempfile
import time
from typing import Callable, Optional, Tuple
from dataclasses import dataclass, field

from .utils import atomic_replace

logger = logging.getLogger(__name__)

# Sliding-window configuration.
_DEFAULT_WINDOW_SECONDS = 60.0          # Per-minute request/token window.
_HOUR_WINDOW_SECONDS = 3600.0          # Rolling-hour token budget window.
_POLL_INTERVAL = 0.2                   # How often to re-check state while waiting.
_TOUCH_INTERVAL = 30.0                  # Activity heartbeat during long waits.

_STATE_SUBDIR = "rate_limits"


@dataclass
class GuardConfig:
    """Configuration for a RateLimitGuard instance.

    All fields have sensible defaults but you should at least set
    ``requests_per_minute`` and ``name``.

    Attributes:
        name: Provider/instance name (used for state filenames).
        state_dir: Directory for shared state files. If None, uses
            ``~/.rate_limit_guard/``.
        requests_per_minute: Max requests in the trailing 60s window.
        cooldown_seconds: Base cooldown after a 429 (seconds).
        cooldown_max_seconds: Ceiling for escalating cooldowns.
        max_wait_seconds: Max cumulative cooldown waiting per acquire_slot.
        tokens_per_minute: Optional input-token budget per minute (0=off).
        tokens_per_hour: Optional input-token budget per rolling hour (0=off).
    """

    name: str = "default"
    state_dir: Optional[str] = None
    requests_per_minute: int = 40
    cooldown_seconds: float = 200.0
    cooldown_max_seconds: float = 1800.0
    max_wait_seconds: float = 3600.0
    tokens_per_minute: int = 0
    tokens_per_hour: int = 0


class _StateLock:
    """Cross-process exclusive lock around the shared state file."""

    def __init__(self, lock_path: str) -> None:
        self._lock_path = lock_path
        self._fd: Optional[int] = None

    def __enter__(self) -> "_StateLock":
        os.makedirs(os.path.dirname(self._lock_path), exist_ok=True)
        self._fd = os.open(self._lock_path, os.O_CREAT | os.O_RDWR, 0o644)
        fcntl.flock(self._fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc_info) -> None:
        if self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            finally:
                os.close(self._fd)
                self._fd = None


class RateLimitGuard:
    """Cross-process rate limiter with shared-state coordination.

    Multiple processes sharing the same ``state_dir`` and ``name`` will
    coordinate: they all see the same sliding-window timestamps, token
    budgets, and cooldown state. A 429 recorded by one process pauses
    traffic from every process.

    Args:
        config: A GuardConfig instance with the provider's rate limits.
    """

    def __init__(self, config: GuardConfig) -> None:
        self.config = config
        self._state_path = os.path.join(
            config.state_dir or self._default_state_dir(),
            _STATE_SUBDIR,
            f"{config.name}.json",
        )
        self._lock_path = os.path.join(
            config.state_dir or self._default_state_dir(),
            _STATE_SUBDIR,
            f"{config.name}.lock",
        )

    @staticmethod
    def _default_state_dir() -> str:
        """Default state directory: ``~/.rate_limit_guard/``."""
        return os.path.join(os.path.expanduser("~"), ".rate_limit_guard")

    @property
    def state_path(self) -> str:
        """Path to the shared JSON state file."""
        return self._state_path

    # ── Shared state I/O ──────────────────────────────────────────────────

    def _load_state(self) -> dict:
        try:
            with open(self._state_path, encoding="utf-8") as f:
                state = json.load(f)
            if not isinstance(state, dict):
                return {}
            return state
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return {}

    def _save_state(self, state: dict) -> None:
        state_dir = os.path.dirname(self._state_path)
        os.makedirs(state_dir, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(dir=state_dir, suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(state, f)
            atomic_replace(tmp_path, self._state_path)
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise

    def _lock(self) -> _StateLock:
        return _StateLock(self._lock_path)

    # ── Window pruning ────────────────────────────────────────────────────

    def _pruned_timestamps(self, state: dict, now: float) -> list:
        raw = state.get("timestamps")
        if not isinstance(raw, list):
            return []
        cutoff = now - _DEFAULT_WINDOW_SECONDS
        return sorted(
            t for t in raw
            if isinstance(t, (int, float)) and cutoff < t <= now + 1.0
        )

    def _token_event_horizon(self) -> float:
        """How long token events must be retained."""
        return (
            _HOUR_WINDOW_SECONDS
            if self.config.tokens_per_hour > 0
            else _DEFAULT_WINDOW_SECONDS
        )

    def _pruned_token_events(self, state: dict, now: float) -> list:
        raw = state.get("token_events")
        if not isinstance(raw, list):
            return []
        cutoff = now - self._token_event_horizon()
        events = []
        for item in raw:
            if (
                isinstance(item, (list, tuple))
                and len(item) == 2
                and isinstance(item[0], (int, float))
                and isinstance(item[1], (int, float))
                and cutoff < item[0] <= now + 1.0
            ):
                events.append([float(item[0]), float(item[1])])
        events.sort(key=lambda e: e[0])
        return events

    # ── Reactive cooldown (429 breaker) ───────────────────────────────────

    def record_rate_limit(
        self, cooldown: Optional[float] = None
    ) -> float:
        """Record that the API returned a 429.

        Writes a shared cooldown so every process pauses traffic and
        resumes only after the window has passed. Consecutive 429s
        (a 429 arriving again after a full cooldown was already waited out)
        escalate the cooldown: base × 2^(n-1), capped at
        ``cooldown_max``. A successful request resets escalation via
        ``clear_rate_limit()``.

        Args:
            cooldown: Override the cooldown duration. If None, uses the
                configured default with escalation. If explicitly set,
                no escalation is applied.

        Returns:
            The cooldown that was applied, in seconds.
        """
        base = (
            cooldown
            if cooldown and cooldown > 0
            else self.config.cooldown_seconds
        )
        now = time.time()
        wait = base
        try:
            with self._lock():
                state = self._load_state()
                consecutive = int(state.get("consecutive_429s") or 0) + 1
                if cooldown is None:
                    exponent = min(consecutive - 1, 16)
                    wait = min(
                        base * (2 ** exponent),
                        self.config.cooldown_max_seconds,
                    )
                state["consecutive_429s"] = consecutive
                # Never shorten an already-recorded longer cooldown.
                state["cooldown_until"] = max(
                    float(state.get("cooldown_until") or 0.0), now + wait
                )
                state["timestamps"] = self._pruned_timestamps(state, now)
                self._save_state(state)
            logger.info(
                "%s rate limit recorded (429 #%d in a row): "
                "all processes pausing %.0fs",
                self.config.name, consecutive, wait,
            )
        except Exception as exc:
            logger.debug("Failed to write rate limit state: %s", exc)
        return wait

    def cooldown_remaining(self) -> Optional[float]:
        """Seconds until the shared 429 cooldown expires, or None if inactive."""
        try:
            state = self._load_state()
            remaining = float(state.get("cooldown_until") or 0.0) - time.time()
            return remaining if remaining > 0 else None
        except Exception:
            return None

    def clear_rate_limit(self) -> None:
        """Clear the 429 cooldown (e.g., after a successful request).

        Resets the consecutive-429 escalation counter. Keeps the
        sliding-window timestamps — the proactive throttle still applies
        after a cooldown clears.
        """
        try:
            with self._lock():
                state = self._load_state()
                if state.get("cooldown_until") or state.get("consecutive_429s"):
                    state.pop("cooldown_until", None)
                    state.pop("consecutive_429s", None)
                    self._save_state(state)
        except Exception as exc:
            logger.debug("Failed to clear rate limit state: %s", exc)

    # ── Proactive global throttle ─────────────────────────────────────────

    def _try_acquire(
        self, now: float, tokens: int = 0
    ) -> Tuple[bool, float, str]:
        """One locked attempt to claim a request slot.

        Returns (acquired, wait_seconds, reason). ``reason`` is "cooldown"
        when a 429 breaker is active, "throttle" when the 60s request/token
        window is full, "token_budget" when the rolling-hour token quota
        would be exceeded.
        """
        with self._lock():
            state = self._load_state()

            cooldown_remaining = (
                float(state.get("cooldown_until") or 0.0) - now
            )
            if cooldown_remaining > 0:
                return False, cooldown_remaining, "cooldown"

            timestamps = self._pruned_timestamps(state, now)
            token_events = self._pruned_token_events(state, now)

            limit = self.config.requests_per_minute
            if len(timestamps) >= limit:
                wait = max(
                    _POLL_INTERVAL, timestamps[0] + _DEFAULT_WINDOW_SECONDS - now
                )
                state["timestamps"] = timestamps
                state["token_events"] = token_events
                state.pop("cooldown_until", None)
                self._save_state(state)
                return False, wait, "throttle"

            tpm = self.config.tokens_per_minute
            if tpm > 0 and tokens > 0 and token_events:
                minute_events = [
                    e for e in token_events if e[0] > now - _DEFAULT_WINDOW_SECONDS
                ]
                spent = sum(t for _, t in minute_events)
                if minute_events and spent + tokens > tpm:
                    wait = max(
                        _POLL_INTERVAL,
                        minute_events[0][0] + _DEFAULT_WINDOW_SECONDS - now,
                    )
                    state["timestamps"] = timestamps
                    state["token_events"] = token_events
                    state.pop("cooldown_until", None)
                    self._save_state(state)
                    return False, wait, "throttle"

            tph = self.config.tokens_per_hour
            if tph > 0 and tokens > 0 and token_events:
                spent_hour = sum(t for _, t in token_events)
                if spent_hour + tokens > tph:
                    needed = spent_hour + tokens - tph
                    freed = 0.0
                    wait = _POLL_INTERVAL
                    for ts, spent_tokens in token_events:
                        freed += spent_tokens
                        wait = max(
                            _POLL_INTERVAL,
                            ts + _HOUR_WINDOW_SECONDS - now,
                        )
                        if freed >= needed:
                            break
                    state["timestamps"] = timestamps
                    state["token_events"] = token_events
                    state.pop("cooldown_until", None)
                    self._save_state(state)
                    return False, wait, "token_budget"

            timestamps.append(now)
            state["timestamps"] = timestamps
            if tokens > 0:
                token_events.append([now, float(tokens)])
            state["token_events"] = token_events
            state.pop("cooldown_until", None)
            self._save_state(state)
            return True, 0.0, ""

    def acquire_slot(
        self,
        interrupt_check: Optional[Callable[[], bool]] = None,
        notify: Optional[Callable[[float, str], None]] = None,
        touch: Optional[Callable[[str], None]] = None,
        tokens: int = 0,
    ) -> bool:
        """Block until a request slot is available, then claim it.

        Waits out any shared 429 cooldown, the request-per-minute sliding
        window, and token budgets (per-minute and per-rolling-hour). Sleeps
        in small increments so callers stay responsive to interrupts.

        Args:
            interrupt_check: Return True to abort the wait.
            notify: Called with (wait_seconds, reason) when a wait starts
                or its reason changes; reason is "cooldown", "throttle",
                or "token_budget".
            touch: Activity callback invoked every ~30s during long waits
                so inactivity monitors know the process is alive.
            tokens: Approximate input tokens of the request, counted
                against the token window when one is configured.

        Returns:
            True once a slot was claimed; False if interrupted.

        Note:
            If the lock or state file is corrupt / inaccessible, this
            degrades to returning True (unthrottled) rather than blocking
            all traffic — the guard never becomes the reason the API is
            unreachable.
        """
        last_reason = None
        last_touch = time.time()

        while True:
            try:
                acquired, wait, reason = self._try_acquire(
                    time.time(), tokens=tokens
                )
            except Exception as exc:
                logger.debug(
                    "%s rate guard degraded (lock/state error): %s",
                    self.config.name, exc,
                )
                return True

            if acquired:
                return True

            if notify is not None and reason != last_reason:
                try:
                    notify(wait, reason)
                except Exception:
                    pass
                last_reason = reason

            deadline = time.time() + wait
            while time.time() < deadline:
                if interrupt_check is not None and interrupt_check():
                    return False
                time.sleep(
                    min(_POLL_INTERVAL, max(0.0, deadline - time.time()))
                )
                if (
                    touch is not None
                    and time.time() - last_touch >= _TOUCH_INTERVAL
                ):
                    last_touch = time.time()
                    try:
                        touch(
                            f"waiting for {self.config.name} rate limit "
                            f"({reason}), {int(deadline - time.time())}s remaining"
                        )
                    except Exception:
                        pass


def format_remaining(seconds: float) -> str:
    """Format seconds remaining into human-readable duration.

        >>> format_remaining(30)
        '30s'
        >>> format_remaining(125)
        '2m 5s'
        >>> format_remaining(3720)
        '1h 2m'
    """
    s = max(0, int(seconds))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        m, sec = divmod(s, 60)
        return f"{m}m {sec}s" if sec else f"{m}m"
    h, remainder = divmod(s, 3600)
    m = remainder // 60
    return f"{h}h {m}m" if m else f"{h}h"
