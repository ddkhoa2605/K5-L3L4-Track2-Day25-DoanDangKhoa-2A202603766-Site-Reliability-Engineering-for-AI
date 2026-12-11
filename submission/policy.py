"""Gateway reliability policy — THIS is the file you edit (Parts B and C).

The frozen gateway (vlab/gateway.py) imports this module and calls the hooks
below on every request. The starter version runs, but it is naive on purpose:
no retry, no circuit breaker, no per-tenant limit, no load shedding. Measure
it first (`make baseline`, `make chaos`), then improve one hook at a time and
measure again. Keep every change you can justify with a number.

Rules: standard library only; do not import from vlab/; keep hook signatures.
"""
from __future__ import annotations

import random
import threading
import time

# --------------------------------------------------------------------------
# Tunables. The lab reads these; justify each value in REPORT.md.
# --------------------------------------------------------------------------
CONFIG = {
    "primary_model": "main-large",
    "fallback_model": "fallback-small",  # used when the primary fails or its breaker is open (B)
    "max_attempts": 3,               # total tries per model (1 = no retry)
    "request_timeout_s": 10.0,       # per provider call
    "max_inflight": 12,              # gateway concurrency cap: 6 decode slots + 6 queued (C)
    "tenant_rate_per_s": 10.0,       # token-bucket refill per tenant, requests/s (C)
    "tenant_burst": 15,              # token-bucket capacity per tenant (C)
    "breaker_failure_threshold": 5,  # consecutive failures that open the breaker (B)
    "breaker_reset_s": 2.0,          # how long the breaker stays open (B)
    "backoff_base_s": 0.05,          # first retry waits U(0, base) (B)
    "backoff_cap_s": 0.4,            # ceiling of the jitter window, half the TTFT SLO (B)
    "retry_after_cap_s": 5.0,        # longest `retry-after` we are willing to sit out (B)
}


# --------------------------------------------------------------------------
# B1 · Retry with backoff
# --------------------------------------------------------------------------
def backoff_delay(attempt: int, retry_after_s: float | None, rng: random.Random) -> float:
    """Seconds to wait before retry number `attempt` (1 = first retry).

    Without `retry-after`: exponential backoff with full jitter,
    U(0, min(cap, base * 2^(attempt-1))), so retries from many requests spread
    out instead of arriving together.
    With `retry-after` (429): wait what the provider asked (up to
    retry_after_cap_s) plus a little jitter. Retrying earlier is a guaranteed
    second 429.
    """
    base = CONFIG["backoff_base_s"]
    if retry_after_s is not None:
        return min(retry_after_s, CONFIG["retry_after_cap_s"]) + rng.uniform(0.0, base)
    return rng.uniform(0.0, min(CONFIG["backoff_cap_s"], base * 2 ** (attempt - 1)))


def is_retryable(status: int) -> bool:
    """Retry only transient failures. 429 (rate limit), 500/502/503/504
    (overload, bad gateway, timeout) can succeed on a later try. Other 4xx
    (400, 401, 403, 404, 422) are deterministic: the same request fails again,
    so a retry only adds load and burns the tenant's quota."""
    return status in (429, 500, 502, 503, 504)


# --------------------------------------------------------------------------
# B2 · Circuit breaker (one instance per model)
# --------------------------------------------------------------------------
class CircuitBreaker:
    """closed -> open after N consecutive failures -> half-open after `reset_s`
    (one probe goes through) -> closed on success, open again on failure.
    While open, the gateway skips this model without calling it."""

    def __init__(self, failure_threshold: int, reset_s: float):
        self.failure_threshold = failure_threshold
        self.reset_s = reset_s
        self.state = "closed"
        self.failures = 0
        self.opened_at = 0.0
        self.lock = threading.Lock()

    def allow(self) -> bool:
        with self.lock:
            if self.state == "closed":
                return True
            # open: wait out reset_s. half-open: a probe is in flight; if it
            # never reports back, let another one through after reset_s.
            if now() - self.opened_at < self.reset_s:
                return False
            self.state = "half_open"
            self.opened_at = now()
            return True

    def record(self, success: bool) -> None:
        with self.lock:
            if success:
                self.state = "closed"
                self.failures = 0
                return
            self.failures += 1
            if self.state == "half_open" or self.failures >= self.failure_threshold:
                self.state = "open"
                self.opened_at = now()


# --------------------------------------------------------------------------
# C1 · Per-tenant token bucket
# --------------------------------------------------------------------------
class TokenBucket:
    """Requests-per-second limit for one tenant: starts full, refills
    `rate_per_s` tokens per second up to `burst`, one token per request."""

    def __init__(self, rate_per_s: float, burst: int):
        self.rate_per_s = rate_per_s
        self.burst = burst
        self.tokens = float(burst)
        self.updated = now()
        self.lock = threading.Lock()

    def allow(self) -> bool:
        with self.lock:
            t = now()
            self.tokens = min(self.burst, self.tokens + (t - self.updated) * self.rate_per_s)
            self.updated = t
            if self.tokens < 1.0:
                return False
            self.tokens -= 1.0
            return True


# --------------------------------------------------------------------------
# C2 · Admission control / load shedding
# --------------------------------------------------------------------------
def should_shed(inflight: int, recent_p95_ttft_ms: float | None) -> bool:
    """Called before a request is admitted. Return True to answer 503 now
    (fast failure) instead of queueing a request that will miss the SLO anyway.
    `inflight` = requests currently inside the gateway.

    Only the concurrency cap is used. A latency trigger on
    `recent_p95_ttft_ms` was left out: that window only updates when requests
    succeed, so it reacts late and can keep shedding after the queue is gone.
    """
    return inflight >= CONFIG["max_inflight"]


def now() -> float:
    return time.monotonic()
