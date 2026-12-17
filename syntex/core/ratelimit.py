"""Rate limiting / pacing.

Two layers:
  * :class:`RateLimiter` — global pause when Microsoft starts 429-ing,
  * :class:`Pacer` — per-thread jittered delay between requests.
"""
from __future__ import annotations

import random
import threading
import time
from typing import Optional


class RateLimiter:
    """Global cooldown shared by every worker thread."""

    def __init__(self, default_pause: float = 60.0, max_pause: float = 900.0) -> None:
        self.default_pause = default_pause
        self.max_pause = max_pause
        self._until = 0.0
        self._lock = threading.Lock()
        self._strikes = 0

    def pause(self, seconds: Optional[float] = None) -> float:
        with self._lock:
            self._strikes += 1
            duration = seconds or min(self.default_pause * self._strikes, self.max_pause)
            self._until = max(self._until, time.time() + duration)
            return duration

    def reset(self) -> None:
        with self._lock:
            self._strikes = 0
            self._until = 0.0

    def wait(self) -> float:
        """Block until the cooldown expires; returns seconds slept."""
        with self._lock:
            remaining = self._until - time.time()
        if remaining <= 0:
            return 0.0
        time.sleep(remaining)
        return remaining

    @property
    def paused(self) -> bool:
        return self._until > time.time()

    @property
    def remaining(self) -> float:
        return max(0.0, self._until - time.time())


class Pacer:
    """Jittered sleep between two requests (per worker)."""

    def __init__(self, delay_min: float = 0.15, delay_max: float = 0.6) -> None:
        self.delay_min = max(0.0, delay_min)
        self.delay_max = max(self.delay_min, delay_max)
        self._last = 0.0

    def sleep(self) -> float:
        delay = random.uniform(self.delay_min, self.delay_max)
        elapsed = time.time() - self._last
        if elapsed < delay:
            time.sleep(delay - elapsed)
        self._last = time.time()
        return delay


class TokenBucket:
    """Optional hard cap: ``rate`` requests per ``period`` seconds."""

    def __init__(self, rate: int, period: float = 60.0) -> None:
        self.rate = max(1, rate)
        self.period = period
        self._tokens = float(self.rate)
        self._updated = time.time()
        self._lock = threading.Lock()

    def acquire(self, tokens: int = 1) -> None:
        while True:
            with self._lock:
                now = time.time()
                self._tokens = min(
                    float(self.rate), self._tokens + (now - self._updated) * (self.rate / self.period)
                )
                self._updated = now
                if self._tokens >= tokens:
                    self._tokens -= tokens
                    return
                wait = (tokens - self._tokens) * (self.period / self.rate)
            time.sleep(max(0.05, wait))
