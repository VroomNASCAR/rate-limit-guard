"""NVIDIA NIM provider configuration for rate-limit-guard.

NVIDIA NIM (integrate.api.nvidia.com) enforces 40 requests/minute per
account.  That budget is shared by every process using the same API key,
so a per-process throttle is not enough.  This module provides
provider-aware defaults and host detection.

Environment overrides (all optional):

    NIM_RPM                  Requests per minute (default: 40)
    NIM_COOLDOWN             Base cooldown after 429 (default: 200s)
    NIM_COOLDOWN_MAX         Ceiling for escalating cooldowns (default: 1800s)
    NIM_MAX_WAIT             Max cumulative cooldown waiting per call (default: 3600s)
    NIM_TPM                  Input tokens per minute (default: 0 / off)
    NIM_TPH                  Input tokens per rolling hour (default: 2,800,000)

Usage::

    from rate_limit_guard.providers.nvidia_nim import create_nim_guard

    guard = create_nim_guard()
    guard.acquire_slot(tokens=estimated_tokens)

    try:
        resp = httpx.post(...)
        if resp.status_code == 429:
            guard.record_rate_limit()
        else:
            guard.clear_rate_limit()
    except Exception:
        guard.record_rate_limit()
"""

from __future__ import annotations

import os
from typing import Optional

from ..core import GuardConfig, RateLimitGuard
from ..utils import base_url_host_matches

NIM_HOST = "integrate.api.nvidia.com"


def _env_int(name: str, default: int) -> int:
    try:
        val = int(float(os.getenv(name, "")))
        return val if val > 0 else default
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float) -> float:
    try:
        val = float(os.getenv(name, ""))
        return val if val > 0 else default
    except (TypeError, ValueError):
        return default


def nim_requests_per_minute() -> int:
    """Default: 40. Override with NIM_RPM."""
    return _env_int("NIM_RPM", 40)


def nim_cooldown_seconds() -> float:
    """Default: 200s. Override with NIM_COOLDOWN."""
    return _env_float("NIM_COOLDOWN", 200.0)


def nim_cooldown_max_seconds() -> float:
    """Default: 1800s. Override with NIM_COOLDOWN_MAX."""
    return max(
        _env_float("NIM_COOLDOWN_MAX", 1800.0),
        nim_cooldown_seconds(),
    )


def nim_max_wait_seconds() -> float:
    """Default: 3600s. Override with NIM_MAX_WAIT."""
    return _env_float("NIM_MAX_WAIT", 3600.0)


def nim_tokens_per_minute() -> int:
    """Default: 0 (off). Override with NIM_TPM."""
    return _env_int("NIM_TPM", 0)


def nim_tokens_per_hour() -> int:
    """Default: 2,800,000. Override with NIM_TPH.

    Hosted NIM enforces an (undocumented) account-level token quota with
    roughly an hour's horizon. Burning ~3.2M input tokens in 2 minutes
    429'd every request — including tiny fresh-session ones — for the
    next ~52 minutes. Default leaves ~10% headroom under that trip point.
    Set to 0 to disable.
    """
    raw = os.getenv("NIM_TPH")
    if raw is not None:
        try:
            return int(float(raw))
        except (TypeError, ValueError):
            pass
    return 2_800_000


def is_nvidia_nim(provider: Optional[str], base_url: Optional[str]) -> bool:
    """True when requests for this provider/base_url hit hosted NIM.

    Host-gated on integrate.api.nvidia.com because the ``nvidia`` provider
    also supports local/on-prem NIM endpoints via a custom base_url, which
    have no cloud rate limit. A bare ``nvidia`` provider with no explicit
    base_url defaults to the hosted endpoint.
    """
    base = str(base_url or "")
    if base:
        return base_url_host_matches(base, NIM_HOST)
    return (provider or "").strip().lower() == "nvidia"


def create_nim_guard(
    state_dir: Optional[str] = None,
) -> RateLimitGuard:
    """Create a RateLimitGuard configured for NVIDIA NIM.

    All parameters are read from environment overrides (see module docstring).
    The shared state file is ``<state_dir>/rate_limits/nvidia_nim.json``
    (default: ``~/.rate_limit_guard/rate_limits/nvidia_nim.json``).
    """
    config = GuardConfig(
        name="nvidia_nim",
        state_dir=state_dir,
        requests_per_minute=nim_requests_per_minute(),
        cooldown_seconds=nim_cooldown_seconds(),
        cooldown_max_seconds=nim_cooldown_max_seconds(),
        max_wait_seconds=nim_max_wait_seconds(),
        tokens_per_minute=nim_tokens_per_minute(),
        tokens_per_hour=nim_tokens_per_hour(),
    )
    return RateLimitGuard(config)
