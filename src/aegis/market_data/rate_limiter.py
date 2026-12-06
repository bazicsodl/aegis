# src/aegis/market_data/rate_limiter.py
from __future__ import annotations

import asyncio
import time
from collections import deque


class AsyncTokenBucket:
    """Prevents exchange REST rate-limit bans across concurrent tasks."""

    def __init__(self, rate_per_second: float, capacity: float) -> None:
        if rate_per_second <= 0 or capacity <= 0:
            raise ValueError("Rate and capacity must be positive.")
        self._rate = rate_per_second
        self._capacity = capacity
        self._tokens = capacity
        self._last_refill = time.monotonic()
        self._lock = asyncio.Lock()

    async def acquire(self, tokens: float = 1.0) -> None:
        while True:
            async with self._lock:
                now = time.monotonic()
                elapsed = max(0.0, now - self._last_refill)
                self._tokens = min(self._capacity, self._tokens + elapsed * self._rate)
                self._last_refill = now

                if self._tokens >= tokens:
                    self._tokens -= tokens
                    return

                deficit = tokens - self._tokens
                wait_for = deficit / self._rate

            await asyncio.sleep(min(wait_for, 1.0))


class AsyncRateLimiter:
    """Async sliding-window rate limiter for exchange REST and WebSocket calls."""

    def __init__(self, max_calls: int = 10, period_seconds: float = 1.0) -> None:
        if max_calls <= 0:
            raise ValueError("max_calls must be positive.")
        if period_seconds <= 0:
            raise ValueError("period_seconds must be positive.")
        self.max_calls = max_calls
        self.period_seconds = period_seconds
        self._timestamps: deque[float] = deque()
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        async with self._lock:
            now = time.monotonic()
            while self._timestamps and (now - self._timestamps[0]) >= self.period_seconds:
                self._timestamps.popleft()

            if len(self._timestamps) >= self.max_calls:
                sleep_for = self.period_seconds - (now - self._timestamps[0])
                if sleep_for > 0:
                    await asyncio.sleep(sleep_for)
                now = time.monotonic()
                while self._timestamps and (now - self._timestamps[0]) >= self.period_seconds:
                    self._timestamps.popleft()

            self._timestamps.append(time.monotonic())

    async def __aenter__(self) -> AsyncRateLimiter:
        await self.acquire()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None