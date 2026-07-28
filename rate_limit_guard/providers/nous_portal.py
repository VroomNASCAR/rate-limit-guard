"""Nous Portal provider configuration for rate-limit-guard.

Nous Portal multiplexes multiple upstream providers (DeepSeek, Kimi, MiMo,
Hermes, ...) behind one endpoint. A 429 can mean either:

(a) The caller's own RPM / RPH / TPM / TPH bucket on Nous is exhausted —
    a genuine rate limit that will last until the bucket resets.
(b) The upstream provider is out of capacity for a specific model —
    transient, clears in seconds, and has nothing to do with the caller's
    quota on Nous.

Tripping the cross-session breaker on (b) blocks ALL Nous requests (and all
models, since Nous is one provider key) for minutes even though the
caller's account is healthy and a different model would have worked.

This module provides:

- ``is_genuine_rate_limit()`` — tells (a) from (b) by inspecting
  ``x-ratelimit-*`` headers and last-known-good state.
- ``create_nous_guard()`` — a RateLimitGuard configured for Nous Portal
  (reactive cooldown only; no proactive throttle since Nous uses
  x-ratelimit-* headers for dynamic backoff).

Usage::

    from rate_limit_guard.providers.nous_portal import (
        create_nous_guard, is_genuine_rate_limit,
    )

    guard = create_nous_guard()
    headers = dict(resp.headers)

    if resp.status_code == 429:
        if is_genuine_rate_limit(headers=headers):
            guard.record_rate_limit()
    else:
        guard.clear_rate_limit()
"""

from __future__ import annotations

import os
import time
from typing import Any, Mapping, Optional

from ..core import GuardConfig, RateLimitGuard


# Buckets with reset windows shorter than this are treated as transient
# (upstream jitter, secondary throttling) rather than a genuine quota
# exhaustion worth a cross-session breaker trip.
_MIN_RESET_FOR_BREAKER_SECONDS = 60.0


def _env_float(name: str, default: float) -> float:
    try:
        val = float(os.getenv(name, ""))
        return val if val > 0 else default
    except (TypeError, ValueError):
        return default


def nous_default_cooldown() -> float:
    """Default cooldown: 300s (5 minutes). Override with NOUS_COOLDOWN."""
    return _env_float("NOUS_COOLDOWN", 300.0)


def parse_reset_seconds(
    headers: Optional[Mapping[str, str]],
) -> Optional[float]:
    """Extract the best reset-time estimate from response headers.

    Priority:
      1. x-ratelimit-reset-requests-1h  (hourly RPH window — most useful)
      2. x-ratelimit-reset-requests     (per-minute RPM window)
      3. retry-after                     (generic HTTP header)

    Returns seconds-from-now, or None if no usable header found.
    """
    if not headers:
        return None

    lowered = {k.lower(): v for k, v in headers.items()}

    for key in (
        "x-ratelimit-reset-requests-1h",
        "x-ratelimit-reset-requests",
        "retry-after",
    ):
        raw = lowered.get(key)
        if raw is not None:
            try:
                val = float(raw)
                if val > 0:
                    return val
            except (TypeError, ValueError):
                pass

    return None


def create_nous_guard(
    state_dir: Optional[str] = None,
    default_cooldown: Optional[float] = None,
) -> RateLimitGuard:
    """Create a RateLimitGuard configured for Nous Portal.

    Nous Portal uses a reactive cooldown (breaker) but not a proactive
    sliding-window throttle — the x-ratelimit-* headers on every response
    provide dynamic backoff guidance, so the proactive window is unnecessary.

    The shared state file is ``<state_dir>/rate_limits/nous.json``.
    """
    cd = default_cooldown if default_cooldown is not None else nous_default_cooldown()
    config = GuardConfig(
        name="nous",
        state_dir=state_dir,
        # No proactive throttle for Nous — rely on x-ratelimit-* headers.
        requests_per_minute=10_000_000,  # effectively unlimited
        cooldown_seconds=cd,
        cooldown_max_seconds=max(cd, 3600.0),
        max_wait_seconds=3600.0,
        tokens_per_minute=0,  # off
        tokens_per_hour=0,    # off — Nous tracks this via headers
    )
    return RateLimitGuard(config)


def record_nous_rate_limit(
    guard: RateLimitGuard,
    *,
    headers: Optional[Mapping[str, str]] = None,
    error_context: Optional[dict[str, Any]] = None,
    default_cooldown: Optional[float] = None,
) -> None:
    """Record a Nous Portal rate limit, parsing reset time from headers.

    Falls back to ``default_cooldown`` (or the guard's configured cooldown)
    if no reset info is available in headers or error context.

    Args:
        guard: The Nous RateLimitGuard instance.
        headers: HTTP response headers from the 429 error.
        error_context: Structured error context (may contain ``reset_at``).
        default_cooldown: Fallback cooldown in seconds.
    """
    now = time.time()
    reset_at = None

    header_seconds = parse_reset_seconds(headers)
    if header_seconds is not None:
        reset_at = now + header_seconds

    if reset_at is None and isinstance(error_context, dict):
        ctx_reset = error_context.get("reset_at")
        if isinstance(ctx_reset, (int, float)) and ctx_reset > now:
            reset_at = float(ctx_reset)

    if reset_at is None:
        cd = default_cooldown or guard.config.cooldown_seconds
        reset_at = now + cd
    elif default_cooldown is not None:
        reset_at = max(reset_at, now + default_cooldown)

    cooldown = reset_at - now
    guard.record_rate_limit(cooldown=cooldown)


def _parse_buckets_from_headers(
    headers: Optional[Mapping[str, str]],
) -> dict[str, tuple[Optional[int], Optional[float]]]:
    """Extract (remaining, reset_seconds) per bucket from x-ratelimit-* headers.

    Returns empty dict when no rate-limit headers are present.
    """
    if not headers:
        return {}

    lowered = {k.lower(): v for k, v in headers.items()}
    if not any(k.startswith("x-ratelimit-") for k in lowered):
        return {}

    def _maybe_int(raw: Optional[str]) -> Optional[int]:
        if raw is None:
            return None
        try:
            return int(float(raw))
        except (TypeError, ValueError):
            return None

    def _maybe_float(raw: Optional[str]) -> Optional[float]:
        if raw is None:
            return None
        try:
            return float(raw)
        except (TypeError, ValueError):
            return None

    result: dict[str, tuple[Optional[int], Optional[float]]] = {}
    for tag in ("requests", "requests-1h", "tokens", "tokens-1h"):
        remaining = _maybe_int(lowered.get(f"x-ratelimit-remaining-{tag}"))
        reset = _maybe_float(lowered.get(f"x-ratelimit-reset-{tag}"))
        if remaining is not None or reset is not None:
            result[tag] = (remaining, reset)
    return result


def _has_exhausted_bucket(
    buckets: Mapping[str, tuple[Optional[int], Optional[float]]],
) -> bool:
    """True when any bucket has remaining == 0 AND a meaningful reset window."""
    for remaining, reset in buckets.values():
        if remaining is None or remaining > 0:
            continue
        if reset is None:
            continue
        if reset >= _MIN_RESET_FOR_BREAKER_SECONDS:
            return True
    return False


def _has_exhausted_bucket_in_object(state: Any) -> bool:
    """Check a RateLimitState-like object for an exhausted bucket.

    Accepts any object with attributes ``requests_min``, ``requests_hour``,
    ``tokens_min``, ``tokens_hour`` — each with ``limit``, ``remaining``,
    and ``reset_seconds`` / ``remaining_seconds_now`` properties.
    """
    for attr in ("requests_min", "requests_hour", "tokens_min", "tokens_hour"):
        bucket = getattr(state, attr, None)
        if bucket is None:
            continue
        limit = getattr(bucket, "limit", 0) or 0
        remaining = getattr(bucket, "remaining", 0) or 0
        reset = getattr(bucket, "remaining_seconds_now", None)
        if reset is None:
            reset = getattr(bucket, "reset_seconds", 0.0) or 0.0
        if limit <= 0:
            continue
        if remaining > 0:
            continue
        if reset >= _MIN_RESET_FOR_BREAKER_SECONDS:
            return True
    return False


def is_genuine_rate_limit(
    *,
    headers: Optional[Mapping[str, str]] = None,
    last_known_state: Optional[Any] = None,
) -> bool:
    """Decide whether a 429 is a real account rate limit vs. upstream capacity.

    Nous Portal multiplexes upstreams (DeepSeek, Kimi, MiMo, Hermes).
    A 429 from an upstream out of capacity should NOT trip the
    cross-session breaker; a real user-quota 429 should.

    We tell the two apart by looking at:

      1. The 429 response's ``x-ratelimit-*`` headers. An exhausted bucket
         (``remaining == 0`` with a reset window >= 60s) is proof of a
         genuine account-level rate limit.
      2. The last-known-good rate-limit state from the previous successful
         response. If any bucket was already near-exhausted with a
         substantial reset window, the current 429 is almost certainly
         genuine.

    If neither signal fires, we treat the 429 as upstream capacity:
    fail the single request, let retry/mixed models proceed, and do NOT
    write the cross-session breaker file.

    Returns True when the evidence points at a genuine account rate limit.
    """
    state = _parse_buckets_from_headers(headers)
    if _has_exhausted_bucket(state):
        return True

    if last_known_state is not None and _has_exhausted_bucket_in_object(
        last_known_state
    ):
        return True

    return False
