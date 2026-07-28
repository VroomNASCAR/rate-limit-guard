"""Tests for rate_limit_guard.core — generic cross-process rate limiter."""

import json
import os
import time

import pytest


@pytest.fixture
def guard_env(tmp_path, monkeypatch):
    """Isolate rate guard state to a temp directory."""
    state_dir = str(tmp_path / "rate_limits_root")
    os.makedirs(state_dir, exist_ok=True)
    return state_dir


@pytest.fixture
def make_guard(guard_env):
    from rate_limit_guard.core import GuardConfig, RateLimitGuard

    def _make(**kwargs):
        defaults = dict(
            name="test_api",
            state_dir=guard_env,
            requests_per_minute=40,
            cooldown_seconds=200.0,
            cooldown_max_seconds=1800.0,
            max_wait_seconds=3600.0,
            tokens_per_minute=0,
            tokens_per_hour=0,
        )
        defaults.update(kwargs)
        return RateLimitGuard(GuardConfig(**defaults))

    return _make


class TestGuardConfig:
    def test_defaults(self, guard_env):
        from rate_limit_guard.core import GuardConfig

        cfg = GuardConfig(name="test", state_dir=guard_env)
        assert cfg.requests_per_minute == 40
        assert cfg.cooldown_seconds == 200.0
        assert cfg.cooldown_max_seconds == 1800.0
        assert cfg.max_wait_seconds == 3600.0
        assert cfg.tokens_per_minute == 0
        assert cfg.tokens_per_hour == 0


class TestCooldown:
    def test_record_and_remaining(self, make_guard):
        guard = make_guard()
        assert guard.cooldown_remaining() is None
        guard.record_rate_limit()
        remaining = guard.cooldown_remaining()
        assert remaining is not None
        assert remaining == pytest.approx(200, abs=2)

    def test_record_never_shortens_existing_cooldown(self, make_guard):
        guard = make_guard()
        guard.record_rate_limit(cooldown=500)
        guard.record_rate_limit(cooldown=100)
        assert guard.cooldown_remaining() == pytest.approx(500, abs=2)

    def test_clear(self, make_guard):
        guard = make_guard()
        guard.record_rate_limit()
        guard.clear_rate_limit()
        assert guard.cooldown_remaining() is None

    def test_clear_keeps_window_timestamps(self, make_guard):
        guard = make_guard()
        assert guard.acquire_slot() is True
        guard.record_rate_limit()
        guard.clear_rate_limit()
        with open(guard.state_path) as f:
            state = json.load(f)
        assert len(state["timestamps"]) == 1
        assert "cooldown_until" not in state

    def test_expired_cooldown_reports_none(self, make_guard):
        guard = make_guard()
        guard.record_rate_limit(cooldown=0.05)
        time.sleep(0.1)
        assert guard.cooldown_remaining() is None


class TestSlidingWindowThrottle:
    def test_acquire_records_timestamp(self, make_guard):
        guard = make_guard()
        assert guard.acquire_slot() is True
        with open(guard.state_path) as f:
            state = json.load(f)
        assert len(state["timestamps"]) == 1
        assert state["timestamps"][0] == pytest.approx(time.time(), abs=2)

    def test_full_window_reports_throttle_wait(self, make_guard):
        guard = make_guard(requests_per_minute=2)
        assert guard.acquire_slot() is True
        assert guard.acquire_slot() is True

        acquired, wait, reason = guard._try_acquire(time.time())
        assert not acquired
        assert reason == "throttle"
        assert 0 < wait <= 60

    def test_old_timestamps_age_out(self, make_guard):
        guard = make_guard(requests_per_minute=2)
        now = time.time()
        assert guard._try_acquire(now - 61)[0]
        assert guard._try_acquire(now - 61)[0]
        acquired, _, _ = guard._try_acquire(now)
        assert acquired

    def test_cooldown_takes_priority_over_window(self, make_guard):
        guard = make_guard()
        guard.record_rate_limit()
        acquired, wait, reason = guard._try_acquire(time.time())
        assert not acquired
        assert reason == "cooldown"
        assert wait == pytest.approx(200, abs=2)

    def test_acquire_interruptible_during_wait(self, make_guard):
        guard = make_guard()
        guard.record_rate_limit()
        start = time.time()
        result = guard.acquire_slot(interrupt_check=lambda: True)
        assert result is False
        assert time.time() - start < 5

    def test_acquire_notifies_reason(self, make_guard):
        guard = make_guard()
        guard.record_rate_limit(cooldown=0.3)
        seen = []
        result = guard.acquire_slot(
            notify=lambda wait, reason: seen.append((wait, reason)),
        )
        assert result is True
        assert seen and seen[0][1] == "cooldown"

    def test_acquire_resumes_after_cooldown_expires(self, make_guard):
        guard = make_guard()
        guard.record_rate_limit(cooldown=0.3)
        start = time.time()
        assert guard.acquire_slot() is True
        assert time.time() - start >= 0.25


class TestEscalatingCooldown:
    def test_first_429_uses_base_cooldown(self, make_guard):
        guard = make_guard()
        assert guard.record_rate_limit() == pytest.approx(200)

    def test_consecutive_429s_escalate(self, make_guard):
        guard = make_guard()
        assert guard.record_rate_limit() == pytest.approx(200)
        assert guard.record_rate_limit() == pytest.approx(400)
        assert guard.record_rate_limit() == pytest.approx(800)

    def test_escalation_caps_at_max(self, make_guard):
        guard = make_guard(cooldown_max_seconds=600)
        guard.record_rate_limit()
        guard.record_rate_limit()
        assert guard.record_rate_limit() == pytest.approx(600)
        assert guard.record_rate_limit() == pytest.approx(600)

    def test_success_resets_escalation(self, make_guard):
        guard = make_guard()
        guard.record_rate_limit()
        guard.record_rate_limit()
        guard.clear_rate_limit()
        assert guard.record_rate_limit() == pytest.approx(200)

    def test_explicit_cooldown_not_escalated(self, make_guard):
        guard = make_guard()
        guard.record_rate_limit()
        guard.record_rate_limit()
        assert guard.record_rate_limit(cooldown=50) == pytest.approx(50)


class TestTokenWindow:
    def test_minute_window_disabled_by_default(self, make_guard):
        guard = make_guard(tokens_per_hour=0)
        now = time.time()
        assert guard._try_acquire(now, tokens=10_000_000)[0]
        assert guard._try_acquire(now, tokens=10_000_000)[0]

    def test_token_budget_throttles(self, make_guard):
        guard = make_guard(tokens_per_minute=300_000)
        now = time.time()
        assert guard._try_acquire(now, tokens=150_000)[0]
        assert guard._try_acquire(now, tokens=140_000)[0]
        acquired, wait, reason = guard._try_acquire(now, tokens=150_000)
        assert not acquired
        assert reason == "throttle"
        assert 0 < wait <= 60

    def test_token_events_age_out(self, make_guard):
        guard = make_guard(tokens_per_minute=300_000)
        now = time.time()
        assert guard._try_acquire(now - 61, tokens=290_000)[0]
        assert guard._try_acquire(now, tokens=290_000)[0]

    def test_single_oversized_request_allowed_on_empty_window(self, make_guard):
        guard = make_guard(tokens_per_minute=100_000)
        assert guard._try_acquire(time.time(), tokens=150_000)[0]


class TestHourlyTokenBudget:
    def test_budget_blocks_when_hour_spend_high(self, make_guard):
        guard = make_guard(tokens_per_hour=2_800_000)
        now = time.time()
        for _ in range(18):
            assert guard._try_acquire(now - 600, tokens=150_000)[0]

        acquired, wait, reason = guard._try_acquire(now, tokens=150_000)
        assert not acquired
        assert reason == "token_budget"
        assert 2900 < wait <= 3600

    def test_budget_frees_as_old_spend_ages_out(self, make_guard):
        guard = make_guard(tokens_per_hour=2_800_000)
        now = time.time()
        for _ in range(18):
            assert guard._try_acquire(now - 3594, tokens=150_000)[0]

        acquired, wait, reason = guard._try_acquire(now, tokens=150_000)
        assert not acquired
        assert reason == "token_budget"
        assert wait <= 10

    def test_small_requests_fit_under_budget(self, make_guard):
        guard = make_guard(tokens_per_hour=2_800_000)
        now = time.time()
        for _ in range(10):
            assert guard._try_acquire(now - 600, tokens=150_000)[0]
        # 1.5M spent; a 40K fresh-session request still fits.
        assert guard._try_acquire(now, tokens=40_000)[0]

    def test_oversized_single_request_allowed_on_empty_window(self, make_guard):
        guard = make_guard(tokens_per_hour=100_000)
        assert guard._try_acquire(time.time(), tokens=150_000)[0]


class TestCorruptState:
    def test_corrupt_state_file_degrades_gracefully(self, make_guard):
        guard = make_guard()
        os.makedirs(os.path.dirname(guard.state_path), exist_ok=True)
        with open(guard.state_path, "w") as f:
            f.write("{not json")
        assert guard.cooldown_remaining() is None
        assert guard.acquire_slot() is True


class TestFormatRemaining:
    def test_seconds(self):
        from rate_limit_guard.core import format_remaining
        assert format_remaining(30) == "30s"

    def test_minutes(self):
        from rate_limit_guard.core import format_remaining
        assert format_remaining(125) == "2m 5s"

    def test_exact_minutes(self):
        from rate_limit_guard.core import format_remaining
        assert format_remaining(120) == "2m"

    def test_hours(self):
        from rate_limit_guard.core import format_remaining
        assert format_remaining(3720) == "1h 2m"


class TestCrossProcessCoordination:
    """Two guard instances sharing the same state dir coordinate."""

    def test_two_guards_share_cooldown(self, guard_env):
        from rate_limit_guard.core import GuardConfig, RateLimitGuard

        g1 = RateLimitGuard(GuardConfig(
            name="shared", state_dir=guard_env, requests_per_minute=40,
        ))
        g2 = RateLimitGuard(GuardConfig(
            name="shared", state_dir=guard_env, requests_per_minute=40,
        ))

        g1.record_rate_limit()
        # g2 should see the same cooldown.
        remaining = g2.cooldown_remaining()
        assert remaining is not None
        assert remaining == pytest.approx(200, abs=2)

    def test_two_guards_share_window(self, guard_env):
        from rate_limit_guard.core import GuardConfig, RateLimitGuard

        cfg = GuardConfig(
            name="shared", state_dir=guard_env, requests_per_minute=2,
        )
        g1 = RateLimitGuard(cfg)
        g2 = RateLimitGuard(cfg)

        assert g1.acquire_slot() is True
        assert g2.acquire_slot() is True  # g2 used g1's timestamp

        acquired, _, reason = g1._try_acquire(time.time())
        assert not acquired
        assert reason == "throttle"
