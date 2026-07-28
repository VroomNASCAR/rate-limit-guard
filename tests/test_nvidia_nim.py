"""Tests for rate_limit_guard.providers.nvidia_nim — NVIDIA NIM provider config."""

import os
import time

import pytest


@pytest.fixture
def nim_env(tmp_path, monkeypatch):
    """Isolate NIM state and env to a temp directory."""
    state_dir = str(tmp_path / "rate_limits_root")
    os.makedirs(state_dir, exist_ok=True)
    monkeypatch.delenv("NIM_RPM", raising=False)
    monkeypatch.delenv("NIM_COOLDOWN", raising=False)
    monkeypatch.delenv("NIM_COOLDOWN_MAX", raising=False)
    monkeypatch.delenv("NIM_MAX_WAIT", raising=False)
    monkeypatch.delenv("NIM_TPM", raising=False)
    monkeypatch.delenv("NIM_TPH", raising=False)
    return state_dir


class TestIsNvidiaNim:
    def test_hosted_base_url_matches(self, nim_env):
        from rate_limit_guard.providers.nvidia_nim import is_nvidia_nim

        assert is_nvidia_nim("nvidia", "https://integrate.api.nvidia.com/v1")
        assert is_nvidia_nim("custom", "https://integrate.api.nvidia.com/v1")

    def test_bare_nvidia_provider_defaults_to_hosted(self, nim_env):
        from rate_limit_guard.providers.nvidia_nim import is_nvidia_nim

        assert is_nvidia_nim("nvidia", None)
        assert is_nvidia_nim("nvidia", "")

    def test_local_nim_endpoint_not_throttled(self, nim_env):
        from rate_limit_guard.providers.nvidia_nim import is_nvidia_nim

        assert not is_nvidia_nim("nvidia", "http://localhost:8000/v1")

    def test_other_providers_not_matched(self, nim_env):
        from rate_limit_guard.providers.nvidia_nim import is_nvidia_nim

        assert not is_nvidia_nim("nous", "https://inference-api.nousresearch.com/v1")
        assert not is_nvidia_nim(None, None)


class TestNimDefaults:
    def test_default_rpm_is_40(self, nim_env):
        from rate_limit_guard.providers.nvidia_nim import nim_requests_per_minute
        assert nim_requests_per_minute() == 40

    def test_default_cooldown_is_200s(self, nim_env):
        from rate_limit_guard.providers.nvidia_nim import nim_cooldown_seconds
        assert nim_cooldown_seconds() == 200.0

    def test_default_tph_is_2_8m(self, nim_env):
        from rate_limit_guard.providers.nvidia_nim import nim_tokens_per_hour
        assert nim_tokens_per_hour() == 2_800_000

    def test_env_overrides(self, nim_env, monkeypatch):
        from rate_limit_guard.providers.nvidia_nim import (
            nim_cooldown_seconds,
            nim_requests_per_minute,
        )

        monkeypatch.setenv("NIM_RPM", "10")
        monkeypatch.setenv("NIM_COOLDOWN", "30")
        assert nim_requests_per_minute() == 10
        assert nim_cooldown_seconds() == 30.0

    def test_env_disable_tph(self, nim_env, monkeypatch):
        from rate_limit_guard.providers.nvidia_nim import nim_tokens_per_hour
        monkeypatch.setenv("NIM_TPH", "0")
        assert nim_tokens_per_hour() == 0


class TestCreateNimGuard:
    def test_guard_uses_nim_defaults(self, nim_env):
        from rate_limit_guard.providers.nvidia_nim import create_nim_guard

        guard = create_nim_guard(state_dir=nim_env)
        assert guard.config.name == "nvidia_nim"
        assert guard.config.requests_per_minute == 40
        assert guard.config.cooldown_seconds == 200.0
        assert guard.config.tokens_per_hour == 2_800_000

    def test_guard_acquire_and_record(self, nim_env):
        from rate_limit_guard.providers.nvidia_nim import create_nim_guard

        guard = create_nim_guard(state_dir=nim_env)
        assert guard.acquire_slot() is True
        guard.record_rate_limit()
        assert guard.cooldown_remaining() is not None
        guard.clear_rate_limit()
        assert guard.cooldown_remaining() is None
