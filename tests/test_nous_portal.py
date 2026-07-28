"""Tests for rate_limit_guard.providers.nous_portal — Nous Portal provider config."""

import json
import os
import time

import pytest


@pytest.fixture
def nous_env(tmp_path, monkeypatch):
    """Isolate Nous state and env to a temp directory."""
    state_dir = str(tmp_path / "rate_limits_root")
    os.makedirs(state_dir, exist_ok=True)
    monkeypatch.delenv("NOUS_COOLDOWN", raising=False)
    return state_dir


class TestParseResetSeconds:
    def test_case_insensitive_headers(self, nous_env):
        from rate_limit_guard.providers.nous_portal import parse_reset_seconds

        headers = {"X-Ratelimit-Reset-Requests-1h": "1200"}
        assert parse_reset_seconds(headers) == 1200.0

    def test_returns_none_for_empty_headers(self):
        from rate_limit_guard.providers.nous_portal import parse_reset_seconds

        assert parse_reset_seconds(None) is None
        assert parse_reset_seconds({}) is None

    def test_ignores_zero_values(self):
        from rate_limit_guard.providers.nous_portal import parse_reset_seconds

        headers = {"x-ratelimit-reset-requests-1h": "0"}
        assert parse_reset_seconds(headers) is None

    def test_ignores_invalid_values(self):
        from rate_limit_guard.providers.nous_portal import parse_reset_seconds

        headers = {"x-ratelimit-reset-requests-1h": "not-a-number"}
        assert parse_reset_seconds(headers) is None

    def test_prefers_hourly_over_per_minute(self):
        from rate_limit_guard.providers.nous_portal import parse_reset_seconds

        headers = {
            "x-ratelimit-reset-requests-1h": "1800",
            "x-ratelimit-reset-requests": "45",
        }
        assert parse_reset_seconds(headers) == 1800.0

    def test_falls_back_to_retry_after(self):
        from rate_limit_guard.providers.nous_portal import parse_reset_seconds

        headers = {"retry-after": "60"}
        assert parse_reset_seconds(headers) == 60.0


class TestCreateNousGuard:
    def test_guard_uses_nous_defaults(self, nous_env):
        from rate_limit_guard.providers.nous_portal import create_nous_guard

        guard = create_nous_guard(state_dir=nous_env)
        assert guard.config.name == "nous"
        # No proactive throttle for Nous.
        assert guard.config.requests_per_minute >= 10_000_000
        assert guard.config.cooldown_seconds == 300.0

    def test_custom_cooldown(self, nous_env):
        from rate_limit_guard.providers.nous_portal import create_nous_guard

        guard = create_nous_guard(state_dir=nous_env, default_cooldown=120.0)
        assert guard.config.cooldown_seconds == 120.0


class TestRecordNousRateLimit:
    def test_records_with_header_reset(self, nous_env):
        from rate_limit_guard.providers.nous_portal import (
            create_nous_guard, record_nous_rate_limit,
        )

        guard = create_nous_guard(state_dir=nous_env)
        headers = {"x-ratelimit-reset-requests-1h": "1800"}
        record_nous_rate_limit(guard, headers=headers)

        assert guard.cooldown_remaining() is not None
        assert guard.cooldown_remaining() == pytest.approx(1800, abs=5)

    def test_records_with_retry_after(self, nous_env):
        from rate_limit_guard.providers.nous_portal import (
            create_nous_guard, record_nous_rate_limit,
        )

        guard = create_nous_guard(state_dir=nous_env)
        headers = {"retry-after": "60"}
        record_nous_rate_limit(guard, headers=headers)

        assert guard.cooldown_remaining() is not None
        assert guard.cooldown_remaining() == pytest.approx(60, abs=2)

    def test_falls_back_to_error_context_reset_at(self, nous_env):
        from rate_limit_guard.providers.nous_portal import (
            create_nous_guard, record_nous_rate_limit,
        )

        guard = create_nous_guard(state_dir=nous_env)
        future_reset = time.time() + 900
        record_nous_rate_limit(
            guard, headers=None, error_context={"reset_at": future_reset},
        )
        assert guard.cooldown_remaining() is not None
        assert guard.cooldown_remaining() == pytest.approx(900, abs=5)

    def test_falls_back_to_default_cooldown(self, nous_env):
        from rate_limit_guard.providers.nous_portal import (
            create_nous_guard, record_nous_rate_limit,
        )

        guard = create_nous_guard(state_dir=nous_env)
        record_nous_rate_limit(guard, headers=None)
        assert guard.cooldown_remaining() is not None
        assert guard.cooldown_remaining() == pytest.approx(300, abs=5)

    def test_custom_default_cooldown(self, nous_env):
        from rate_limit_guard.providers.nous_portal import (
            create_nous_guard, record_nous_rate_limit,
        )

        guard = create_nous_guard(state_dir=nous_env, default_cooldown=120.0)
        record_nous_rate_limit(guard, headers=None)
        assert guard.cooldown_remaining() == pytest.approx(120, abs=5)


class TestIsGenuineRateLimit:
    def test_exhausted_hourly_bucket_in_429_headers_is_genuine(self):
        from rate_limit_guard.providers.nous_portal import is_genuine_rate_limit

        headers = {
            "x-ratelimit-limit-requests-1h": "800",
            "x-ratelimit-remaining-requests-1h": "0",
            "x-ratelimit-reset-requests-1h": "3100",
            "x-ratelimit-limit-requests": "200",
            "x-ratelimit-remaining-requests": "198",
            "x-ratelimit-reset-requests": "40",
        }
        assert is_genuine_rate_limit(headers=headers) is True

    def test_exhausted_tokens_bucket_is_genuine(self):
        from rate_limit_guard.providers.nous_portal import is_genuine_rate_limit

        headers = {
            "x-ratelimit-limit-tokens": "800000",
            "x-ratelimit-remaining-tokens": "0",
            "x-ratelimit-reset-tokens": "45",
            "x-ratelimit-limit-tokens-1h": "8000000",
            "x-ratelimit-remaining-tokens-1h": "0",
            "x-ratelimit-reset-tokens-1h": "1800",
        }
        assert is_genuine_rate_limit(headers=headers) is True

    def test_healthy_headers_on_429_are_upstream_capacity(self):
        from rate_limit_guard.providers.nous_portal import is_genuine_rate_limit

        headers = {
            "x-ratelimit-limit-requests": "200",
            "x-ratelimit-remaining-requests": "198",
            "x-ratelimit-reset-requests": "40",
            "x-ratelimit-limit-requests-1h": "800",
            "x-ratelimit-remaining-requests-1h": "750",
            "x-ratelimit-reset-requests-1h": "3100",
            "x-ratelimit-limit-tokens": "800000",
            "x-ratelimit-remaining-tokens": "790000",
            "x-ratelimit-reset-tokens": "40",
            "x-ratelimit-limit-tokens-1h": "8000000",
            "x-ratelimit-remaining-tokens-1h": "7800000",
            "x-ratelimit-reset-tokens-1h": "3100",
        }
        assert is_genuine_rate_limit(headers=headers) is False

    def test_bare_429_with_no_headers_is_upstream(self):
        from rate_limit_guard.providers.nous_portal import is_genuine_rate_limit

        assert is_genuine_rate_limit(headers=None) is False
        assert is_genuine_rate_limit(headers={}) is False

    def test_exhausted_bucket_with_short_reset_is_not_genuine(self):
        from rate_limit_guard.providers.nous_portal import is_genuine_rate_limit

        headers = {
            "x-ratelimit-limit-requests": "200",
            "x-ratelimit-remaining-requests": "0",
            "x-ratelimit-reset-requests": "30",
        }
        assert is_genuine_rate_limit(headers=headers) is False

    def test_none_last_state_and_no_headers_is_upstream(self):
        from rate_limit_guard.providers.nous_portal import is_genuine_rate_limit

        assert is_genuine_rate_limit(
            headers=None, last_known_state=None
        ) is False
