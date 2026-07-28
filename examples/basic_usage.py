"""Example: using rate-limit-guard with httpx to call an LLM API.

This shows the typical pattern: acquire a slot before the request,
then record/clear the rate limit based on the response.

Run:
    python examples/httpx_example.py
"""

import sys
import os

# Add parent dir to path so we can import without installing.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from rate_limit_guard.core import RateLimitGuard, GuardConfig, format_remaining


def example_basic():
    """Basic usage: throttle requests to 40/min."""
    guard = RateLimitGuard(GuardConfig(
        name="example_api",
        requests_per_minute=5,  # low limit for demonstration
        state_dir="/tmp/rate_limit_guard_example",
    ))

    print(f"State file: {guard.state_path}")
    print(f"Cooldown remaining: {guard.cooldown_remaining()}")

    for i in range(10):
        print(f"\n--- Request {i+1} ---")

        # Check if we're in a cooldown.
        remaining = guard.cooldown_remaining()
        if remaining:
            print(f"  ⏳ Cooldown active: {format_remaining(remaining)} remaining")
            print(f"  (In practice, acquire_slot() would block until it clears)")

        # acquire_slot() blocks until a slot is available.
        # We pass a short timeout via interrupt_check for the demo.
        deadline = [time.time() + 2]  # 2 second timeout
        acquired = guard.acquire_slot(
            interrupt_check=lambda: time.time() > deadline[0],
            notify=lambda wait, reason: print(
                f"  ⏸️  Waiting {format_remaining(wait)} ({reason})..."
            ),
        )

        if not acquired:
            print("  ❌ Interrupted before slot acquired.")
            continue

        print("  ✅ Slot acquired — making request...")

        # Simulate a 429 every 3rd request.
        if i > 0 and i % 3 == 0:
            print("  🚫 Got 429! Recording rate limit...")
            wait = guard.record_rate_limit()
            print(f"  Cooldown set: {format_remaining(wait)}")
        else:
            print("  ✅ Request succeeded!")
            guard.clear_rate_limit()

    # Clean up (optional — state file persists for cross-process coordination).
    import shutil
    shutil.rmtree("/tmp/rate_limit_guard_example", ignore_errors=True)


def example_token_budget():
    """Token-aware budgeting: track input tokens for LLM APIs."""
    guard = RateLimitGuard(GuardConfig(
        name="llm_tokens",
        requests_per_minute=100,
        tokens_per_minute=500_000,
        tokens_per_hour=2_000_000,
        state_dir="/tmp/rate_limit_guard_tokens",
    ))

    print("\n=== Token-Aware Budgeting ===")
    print(f"Token budgets: {guard.config.tokens_per_minute}/min, "
          f"{guard.config.tokens_per_hour}/hour")

    # Simulate a large request.
    estimated_tokens = 200_000
    print(f"\nSending request with ~{estimated_tokens} input tokens...")
    acquired = guard.acquire_slot(tokens=estimated_tokens)
    print(f"Acquired: {acquired}")

    # Simulate another large request that might exceed the minute budget.
    estimated_tokens_2 = 350_000
    print(f"\nSending request with ~{estimated_tokens_2} input tokens...")
    acquired_2, wait, reason = guard._try_acquire(
        __import__("time").time(), tokens=estimated_tokens_2
    )
    if acquired_2:
        print("Acquired immediately.")
    else:
        print(f"Throttled! Reason: {reason}, wait: {format_remaining(wait)}")

    import shutil
    shutil.rmtree("/tmp/rate_limit_guard_tokens", ignore_errors=True)


def example_cross_process():
    """Two guard instances coordinate via shared state file."""
    shared_state = "/tmp/rate_limit_guard_cross"

    guard_a = RateLimitGuard(GuardConfig(
        name="shared_api",
        requests_per_minute=40,
        state_dir=shared_state,
    ))
    guard_b = RateLimitGuard(GuardConfig(
        name="shared_api",
        requests_per_minute=40,
        state_dir=shared_state,
    ))

    print("\n=== Cross-Process Coordination ===")
    print(f"Guard A state: {guard_a.state_path}")
    print(f"Guard B state: {guard_b.state_path}")
    print(f"Same file? {guard_a.state_path == guard_b.state_path}")

    # Guard A records a rate limit.
    guard_a.record_rate_limit()
    print("\nGuard A recorded a 429...")
    print(f"Guard A cooldown: {format_remaining(guard_a.cooldown_remaining())}")

    # Guard B sees the same cooldown.
    print(f"Guard B sees cooldown: {format_remaining(guard_b.cooldown_remaining())}")
    print("✅ Both guards share the same state!")

    import shutil
    shutil.rmtree(shared_state, ignore_errors=True)


if __name__ == "__main__":
    import time

    print("=" * 60)
    print("rate-limit-guard examples")
    print("=" * 60)

    example_basic()
    example_token_budget()
    example_cross_process()

    print("\n" + "=" * 60)
    print("All examples complete!")
    print("=" * 60)
