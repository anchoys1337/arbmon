from __future__ import annotations

from arbmon.core.clock import Clock


class TokenBucket:
    def __init__(self, rate_per_s: float, capacity: float, clock: Clock) -> None:
        if rate_per_s <= 0 or capacity <= 0:
            raise ValueError("rate_per_s and capacity must be positive")
        self._rate = rate_per_s
        self._capacity = capacity
        self._tokens = capacity
        self._clock = clock
        self._last = clock.monotonic()

    def _refill(self) -> None:
        now = self._clock.monotonic()
        elapsed = now - self._last
        if elapsed > 0:
            self._tokens = min(self._capacity, self._tokens + elapsed * self._rate)
            self._last = now

    def try_acquire(self, tokens: float = 1.0) -> bool:
        self._refill()
        # Малое смещение: накопление float не должно лишить ресурса запрос, который уже прошёл.
        if self._tokens + 1e-9 >= tokens:
            self._tokens -= tokens
            return True
        return False

    def delay_until_available(self, tokens: float = 1.0) -> float:
        self._refill()
        deficit = tokens - self._tokens
        return 0.0 if deficit <= 0 else deficit / self._rate
