# rate-limit-guard

**Cross-process API rate limiting for Python** — proactive throttle, reactive cooldown, escalating backoff, and token budget tracking. Battle-tested on NVIDIA NIM and Nous Portal, generalized for any API.

[![Python 3.8+](https://img.shields.io/badge/python-3.8+-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![Tests](https://img.shields.io/badge/tests-passing-brightgreen.svg)](#testing)

---

## The Problem

You have multiple processes hitting the same API — a CLI, a background worker, a web server, maybe a cron job — and they all share the same rate limit quota. A per-process throttle isn't enough: the API enforces the limit at the **account** level, not the process level.

**NVIDIA NIM** enforces 40 requests/minute per account. **Nous Portal** enforces requests-per-hour and tokens-per-hour. When one process trips the limit, *every* process needs to back off — not just the one that got the 429.

And it's not just requests. LLM APIs also enforce **token budgets**: burning 3.2M input tokens in 2 minutes on NIM gets every request 429'd for the next ~52 minutes. A rate limiter that only counts requests can't protect against that.

## The Solution

`rate-limit-guard` coordinates all your processes through a single shared state file:

```
┌──────────┐    ┌──────────┐    ┌──────────┐
│ Process A│    │ Process B│    │ Process C│
 └────────┘     └────────┘     └────────┘
      │              │              │
      ▼              ▼              ▼
   ┌────────────────────────────────────┐
   │   Shared JSON state file           │
   │   (fcntl-locked, atomic writes)    │
   │                                    │
   │   • sliding-window timestamps      │
   │   • token spend events             │
   │   • cooldown_until timestamp       │
   │   • consecutive_429s counter       │
   └────────────────────────────────────┘
```

### Two layers of protection

**Layer 1 — Proactive throttle** (`acquire_slot()`): before every API call, checks:
- Active cooldown (from a prior 429)
- Request count in the trailing 60s window (e.g., 40 req/min)
- Token spend in the trailing minute and rolling hour

If any budget is exceeded, it **blocks** until the window slides enough to fit the request. This prevents most 429s from ever happening.

**Layer 2 — Reactive cooldown** (`record_rate_limit()`): when a 429 still slips through:
- Records a shared cooldown (default 200s) that every process waits out
- Consecutive 429s **escalate** exponentially: 200s → 400s → 800s → 1600s → 1800s (capped). If the base wait didn't refill the quota, the quota is deeper than the wait.
- A single successful request resets the escalation counter
- The cooldown is shared — if Process A gets a 429, Process B sees the cooldown too

### Key design decisions

- **Cross-process coordination**: shared JSON state file + `fcntl.flock` — no Redis, no database, no daemon
- **Interruptible waits**: `acquire_slot()` accepts an `interrupt_check` callback so you can abort on Ctrl+C
- **Graceful degradation**: if the state file is corrupt or inaccessible, the guard lets the request through — it never becomes the reason the API is unreachable
- **Token-aware**: optional `tokens_per_minute` and `tokens_per_hour` budgets for LLM APIs that enforce input-token quotas

## Quick Start

```bash
pip install rate-limit-guard
```

### Basic usage

```python
from rate_limit_guard.core import RateLimitGuard, GuardConfig

guard = RateLimitGuard(GuardConfig(
    name="my_api",
    requests_per_minute=40,
))

# Before making an API call:
guard.acquire_slot()

try:
    response = client.post(url, json=payload)
    if response.status_code == 429:
        guard.record_rate_limit()
    else:
        guard.clear_rate_limit()
except Exception:
    guard.record_rate_limit()
```

### Token-aware budgeting (for LLM APIs)

```python
guard = RateLimitGuard(GuardConfig(
    name="llm_api",
    requests_per_minute=40,
    tokens_per_minute=500_000,
    tokens_per_hour=2_800_000,
))

# Pass estimated input tokens — the guard tracks them against budgets.
guard.acquire_slot(tokens=estimated_tokens)
```

### NVIDIA NIM (built-in provider)

```python
from rate_limit_guard.providers.nvidia_nim import create_nim_guard

guard = create_nim_guard()  # reads NIM_RPM, NIM_TPH, etc. from env
guard.acquire_slot(tokens=estimated_tokens)
```

### Nous Portal (built-in provider)

```python
from rate_limit_guard.providers.nous_portal import (
    create_nous_guard, is_genuine_rate_limit,
)

guard = create_nous_guard()

if response.status_code == 429:
    if is_genuine_rate_limit(headers=dict(response.headers)):
        # Real account-level rate limit — trip the cross-session breaker
        record_nous_rate_limit(guard, headers=dict(response.headers))
    # else: upstream capacity issue, don't trip the breaker
else:
    guard.clear_rate_limit()
```

## Configuration Reference

### GuardConfig

| Field | Default | Description |
|-------|---------|-------------|
| `name` | `"default"` | Provider/instance name (used for state filenames) |
| `state_dir` | `~/.rate_limit_guard/` | Directory for shared state files |
| `requests_per_minute` | `40` | Max requests in the trailing 60s window |
| `cooldown_seconds` | `200.0` | Base cooldown after a 429 (seconds) |
| `cooldown_max_seconds` | `1800.0` | Ceiling for escalating cooldowns |
| `max_wait_seconds` | `3600.0` | Max cumulative cooldown waiting per `acquire_slot()` |
| `tokens_per_minute` | `0` (off) | Input-token budget per minute |
| `tokens_per_hour` | `0` (off) | Input-token budget per rolling hour |

### NVIDIA NIM environment overrides

| Variable | Default | Effect |
|----------|---------|--------|
| `NIM_RPM` | `40` | Requests per minute |
| `NIM_COOLDOWN` | `200` | Base cooldown after a 429 (seconds) |
| `NIM_COOLDOWN_MAX` | `1800` | Ceiling for escalating cooldowns |
| `NIM_MAX_WAIT` | `3600` | Max cumulative cooldown waiting per call |
| `NIM_TPM` | `0` (off) | Input tokens per minute |
| `NIM_TPH` | `2,800,000` | Input tokens per rolling hour |

### Nous Portal environment overrides

| Variable | Default | Effect |
|----------|---------|--------|
| `NOUS_COOLDOWN` | `300` | Default cooldown when no header reset info (seconds) |

## How It Works

### Shared state file

Each guard writes a JSON file at `<state_dir>/rate_limits/<name>.json` containing:

```json
{
  "timestamps": [1785278668.09, 1785278670.77, ...],
  "token_events": [[1785277097.02, 6592.0], [1785277110.61, 7906.0], ...],
  "cooldown_until": 1785278900.0,
  "consecutive_429s": 2
}
```

- `timestamps` — request timestamps in the trailing 60s window (pruned on every access)
- `token_events` — `[timestamp, token_count]` pairs within the token event horizon (1 hour if hourly budget is on, else 1 minute)
- `cooldown_until` — epoch timestamp when the cooldown expires (absent = no active cooldown)
- `consecutive_429s` — escalation counter for the exponential backoff

All writes are atomic (temp file + `os.replace`), and all reads/writes are guarded by `fcntl.flock` for cross-process safety.

### Escalating cooldown

When 429s come in quick succession (a 429 arriving again after a full cooldown was already waited out), the cooldown escalates:

| Consecutive 429 | Cooldown |
|-----------------|----------|
| 1st | 200s (base) |
| 2nd | 400s |
| 3rd | 800s |
| 4th | 1600s |
| 5th | 1800s (capped) |

A single successful request (`clear_rate_limit()`) resets the counter to zero.

If you pass an explicit `cooldown` value to `record_rate_limit(cooldown=X)`, no escalation is applied — the value is taken literally. This is for providers that send a `Retry-After` header with an exact reset time.

### Why `fcntl.flock` and not Redis?

The guard is designed for the simplest deployment: a single machine running multiple processes. `fcntl.flock` is zero-dependency, zero-infrastructure, and works on any POSIX system. If you need multi-machine coordination, you'd swap the lock/state backend for Redis — but most rate limit problems are per-machine (or can be handled with per-machine guards that each respect the account-level limit independently with conservative budgets).

### Nous Portal: genuine vs. upstream 429

Nous Portal multiplexes multiple upstream providers (DeepSeek, Kimi, MiMo, Hermes) behind one endpoint. A 429 can mean:

- **(a) Account-level rate limit**: your RPM/RPH budget is exhausted. Lasts until the bucket resets.
- **(b) Upstream capacity issue**: the specific model's upstream is overloaded. Clears in seconds, and a different model would have worked.

Tripping the cross-session breaker on (b) is a bug: it blocks ALL Nous models for minutes when the caller's account is healthy. `is_genuine_rate_limit()` tells the two apart by inspecting `x-ratelimit-*` headers — if any bucket shows `remaining == 0` with a reset window ≥ 60s, it's genuine.

## Testing

```bash
# Install with test dependencies
pip install -e ".[test]"

# Run tests
pytest tests/ -v
```

All tests use temp directories for isolation — they never touch your real state files.

## Examples

See [`examples/basic_usage.py`](examples/basic_usage.py) for a complete runnable demo covering:
- Basic request throttling
- Token budget tracking
- Cross-process coordination

```bash
python examples/basic_usage.py
```

## Origin

This library was extracted from [Hermes Agent](https://github.com/NousResearch/hermes-agent) (`agent/nvidia_rate_guard.py` and `agent/nous_rate_guard.py`), where it coordinates the CLI, gateway, cron jobs, and auxiliary processes to share a single NVIDIA NIM / Nous Portal account without tripping rate limits. The core was generalized from provider-specific code to work with any API.

## License

MIT — see [LICENSE](LICENSE).
