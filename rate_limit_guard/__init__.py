"""rate-limit-guard: Cross-process API rate limiting for Python.

A provider-agnostic rate limiter that coordinates multiple processes through
a shared state file. Extracted from Hermes Agent's NVIDIA NIM and Nous Portal
rate guards.

Quick start::

    from rate_limit_guard.core import RateLimitGuard, GuardConfig

    guard = RateLimitGuard(GuardConfig(
        name="my_api",
        requests_per_minute=40,
    ))

    guard.acquire_slot()
    try:
        response = make_request()
        if response.status_code == 429:
            guard.record_rate_limit()
        else:
            guard.clear_rate_limit()
    except Exception:
        guard.record_rate_limit()

For NVIDIA NIM::

    from rate_limit_guard.providers.nvidia_nim import create_nim_guard
    guard = create_nim_guard()
    guard.acquire_slot(tokens=estimated_tokens)

For Nous Portal::

    from rate_limit_guard.providers.nous_portal import create_nous_guard
    guard = create_nous_guard()
"""

from .core import RateLimitGuard, GuardConfig, format_remaining

__version__ = "1.0.0"
__all__ = [
    "RateLimitGuard",
    "GuardConfig",
    "format_remaining",
]
