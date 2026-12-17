"""Thread-safe rotating proxy pool.

Merged behaviour from every old build:
  * load from file / URL sources,
  * concurrent validation against a test URL,
  * round-robin rotation with per-proxy dead cooldown,
  * automatic refill when the pool runs dry,
  * per-proxy request counters (``rotate_every``).
"""
from __future__ import annotations

import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Dict, Iterable, List, Optional

from ..config import ProxyConfig, normalize_proxy


class ProxyExhausted(Exception):
    """No live proxies left."""


class ProxyPool:
    def __init__(self, config: Optional[ProxyConfig] = None, logger=None) -> None:
        self.config = config or ProxyConfig()
        self.logger = logger or (lambda *_: None)
        self._lock = threading.RLock()
        self._proxies: List[str] = []
        self._dead: Dict[str, float] = {}
        self._counts: Dict[str, int] = {}
        self._index = 0
        self._last_refresh = 0.0

    # -- loading ---------------------------------------------------------- #
    def load(self, proxies: Optional[Iterable[str]] = None, validate: Optional[bool] = None) -> int:
        """Load from an explicit list, the config file, or the built-in sources."""
        candidates: List[str] = []
        if proxies is not None:
            candidates = [normalize_proxy(p) for p in proxies if str(p).strip()]
        else:
            if self.config.file:
                from ..config import load_proxy_file

                candidates = load_proxy_file(self.config.file)
            if not candidates and self.config.sources:
                candidates = self._fetch_sources()
        candidates = list(dict.fromkeys(c for c in candidates if c))
        if not candidates:
            return 0
        if validate if validate is not None else self.config.validate:
            candidates = self.validate_batch(candidates)
        with self._lock:
            self._proxies = candidates[: self.config.pool_limit]
            self._dead.clear()
            self._counts = {p: 0 for p in self._proxies}
            self._index = 0
            self._last_refresh = time.time()
        self.logger(f"proxy pool ready: {len(self._proxies)} live")
        return len(self._proxies)

    def _fetch_sources(self) -> List[str]:
        import urllib.request

        out: List[str] = []
        for url in self.config.sources:
            try:
                with urllib.request.urlopen(url, timeout=15) as response:
                    body = response.read().decode("utf-8", "ignore")
                out.extend(
                    normalize_proxy(line.strip())
                    for line in body.splitlines()
                    if line.strip() and ":" in line and not line.startswith("#")
                )
            except Exception as exc:  # noqa: BLE001
                self.logger(f"proxy source failed ({url[:40]}): {type(exc).__name__}")
        return out

    # -- validation ------------------------------------------------------- #
    def validate(self, proxy: str) -> bool:
        try:
            from .http import HTTPClient

            with HTTPClient(
                proxy, timeout=self.config.validate_timeout, retries=0, verify=False
            ) as client:
                response = client.get(self.config.test_url, timeout=self.config.validate_timeout)
                return response.ok
        except Exception:
            return False

    def validate_batch(self, proxies: Iterable[str], workers: int = 50) -> List[str]:
        proxies = list(proxies)
        if not proxies:
            return []
        alive: List[str] = []
        with ThreadPoolExecutor(max_workers=min(workers, len(proxies))) as pool:
            futures = {pool.submit(self.validate, p): p for p in proxies}
            for future in as_completed(futures):
                try:
                    if future.result():
                        alive.append(futures[future])
                except Exception:
                    pass
        self.logger(f"proxy validation: {len(alive)}/{len(proxies)} alive")
        return alive

    # -- rotation --------------------------------------------------------- #
    def acquire(self) -> Optional[str]:
        """Next usable proxy (round-robin, skips proxies in dead cooldown)."""
        if not self.config.enabled:
            return None
        with self._lock:
            if not self._proxies:
                return None
            now = time.time()
            total = len(self._proxies)
            for _ in range(total):
                proxy = self._proxies[self._index % total]
                self._index = (self._index + 1) % max(total, 1)
                if self._dead.get(proxy, 0) > now:
                    continue
                self._counts[proxy] = self._counts.get(proxy, 0) + 1
                return proxy
        if now - self._last_refresh > self.config.refresh_gap:
            self.maybe_refill()
        raise ProxyExhausted("all proxies are cooling down")

    def mark_dead(self, proxy: Optional[str], cooldown: Optional[int] = None) -> None:
        if not proxy:
            return
        with self._lock:
            self._dead[proxy] = time.time() + (cooldown or self.config.dead_cooldown)

    def mark_rate_limited(self, proxy: Optional[str], cooldown: int = 30) -> None:
        self.mark_dead(proxy, cooldown)

    def live_count(self) -> int:
        now = time.time()
        with self._lock:
            return sum(1 for p in self._proxies if self._dead.get(p, 0) <= now)

    def maybe_refill(self) -> int:
        """Top the pool back up when it dips under ``min_pool``."""
        if not self.config.enabled:
            return 0
        if self.live_count() >= self.config.min_pool:
            return 0
        if time.time() - self._last_refresh < self.config.refresh_gap:
            return 0
        self.logger("proxy pool low — refilling")
        return self.load()

    def stats(self) -> Dict[str, int]:
        with self._lock:
            return {
                "total": len(self._proxies),
                "live": self.live_count(),
                "dead": len([p for p, t in self._dead.items() if t > time.time()]),
            }

    def as_list(self) -> List[str]:
        with self._lock:
            return list(self._proxies)

    def __len__(self) -> int:
        return len(self._proxies)

    def __bool__(self) -> bool:
        return bool(self._proxies)

    @staticmethod
    def random_pick(proxies: List[str]) -> Optional[str]:
        return random.choice(proxies) if proxies else None
