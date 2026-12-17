"""Module base class + the execution context every checker receives.

A module knows nothing about threads, proxies or frontends: it gets a
:class:`Ctx` and a :class:`Combo`, and returns one :class:`Result`. That is
why the CLI, the GUI and the Telegram bot all produce byte-identical output.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field, asdict
from typing import Any, Dict, Optional

from ..config import Config
from ..core import (
    EventBus,
    FatalError,
    HTTPClient,
    ProxyDeadError,
    ProxyPool,
    RateLimited,
    TransientError,
    build_client,
)
from ..models import Combo, ModuleInfo, Result, Status


class AuthCache:
    """Per-run token cache so 5 modules don't log in 5 times."""

    def __init__(self, ttl: float = 900.0) -> None:
        self.ttl = ttl
        self._data: Dict[str, tuple] = {}

    def get(self, key: str) -> Optional[Any]:
        item = self._data.get(key)
        if not item:
            return None
        value, expires = item
        if expires < time.time():
            self._data.pop(key, None)
            return None
        return value

    def put(self, key: str, value: Any) -> Any:
        self._data[key] = (value, time.time() + self.ttl)
        return value

    def drop(self, key: str) -> None:
        self._data.pop(key, None)

    def clear(self) -> None:
        self._data.clear()


class Ctx:
    """Config + shared services handed to every module call."""

    def __init__(
        self,
        config: Config,
        bus: Optional[EventBus] = None,
        proxy_pool: Optional[ProxyPool] = None,
        auth_cache: Optional[AuthCache] = None,
    ) -> None:
        self.config = config
        self.bus = bus
        self.proxy_pool = proxy_pool
        self.auth = auth_cache if auth_cache is not None else AuthCache()

    # -- logging ---------------------------------------------------------- #
    def log(self, message: str, level: str = "info") -> None:
        if self.bus is not None:
            self.bus.log(message, level)

    def hit(self, result: Result) -> None:
        if self.bus is not None:
            self.bus.emit("hit", result)

    # -- http ------------------------------------------------------------- #
    def client(
        self,
        proxy: Optional[str] = None,
        *,
        cookies: Optional[Dict[str, str]] = None,
        headers: Optional[Dict[str, str]] = None,
        timeout: Optional[int] = None,
    ) -> HTTPClient:
        opts = dict(vars(self.config.general))
        if timeout:
            opts["timeout"] = timeout
        return build_client(opts, proxy, headers=headers or {}, cookies=cookies or {})

    # -- auth (lazy import keeps module graph acyclic) -------------------- #
    def ms_token(self, combo: Combo, proxy: Optional[str] = None):
        from . import ms_auth

        return ms_auth.get_account_token(self, combo, proxy)

    def xbox(self, combo: Combo, proxy: Optional[str] = None):
        from . import ms_auth

        return ms_auth.get_xbox(combo, self, proxy)


class BaseModule:
    """Every checker implements :meth:`check`."""

    name: str = "base"
    label: str = "Base"
    description: str = ""
    needs_password: bool = True
    needs_cookies: bool = False
    aliases: tuple = ()
    icon: str = "•"

    # -- helpers ---------------------------------------------------------- #
    @property
    def info(self) -> ModuleInfo:
        return ModuleInfo(
            name=self.name,
            label=self.label,
            description=self.description,
            needs_password=self.needs_password,
            needs_cookies=self.needs_cookies,
            aliases=tuple(self.aliases or ()),
            icon=self.icon,
        )

    def result(self, combo: Combo, status: str = Status.UNKNOWN, detail: str = "",
               proxy: str = "", **data: Any) -> Result:
        return Result(
            email=combo.email,
            module=self.name,
            status=status,
            detail=detail,
            data={k: v for k, v in data.items() if v is not None},
            source=combo.source,
            combo=combo.raw,
            proxy=proxy or "",
        )

    def skip(self, combo: Combo, reason: str) -> Result:
        return self.result(combo, Status.SKIPPED, reason)

    def fail(self, combo: Combo, exc: BaseException, proxy: str = "") -> Result:
        if isinstance(exc, RateLimited):
            return self.result(combo, Status.BLOCKED, "rate limited", proxy)
        if isinstance(exc, ProxyDeadError):
            return self.result(combo, Status.ERROR, "proxy dead", proxy)
        if isinstance(exc, FatalError):
            return self.result(combo, Status.INVALID, str(exc)[:200] or "fatal", proxy)
        if isinstance(exc, TransientError):
            return self.result(combo, Status.ERROR, str(exc)[:200], proxy)
        return self.result(combo, Status.ERROR, f"{type(exc).__name__}: {str(exc)[:180]}", proxy)

    # -- entry ------------------------------------------------------------ #
    def check(self, combo: Combo, ctx: Ctx, proxy: Optional[str] = None) -> Result:
        raise NotImplementedError

    def run(self, combo: Combo, ctx: Ctx, proxy: Optional[str] = None) -> Result:
        started = time.time()
        try:
            result = self.check(combo, ctx, proxy)
        except Exception as exc:  # noqa: BLE001 — one bad combo must not kill the run
            result = self.fail(combo, exc, proxy or "")
        result.duration = round(time.time() - started, 2)
        if result.status in (Status.HIT, Status.VALID) and ctx.bus is not None:
            ctx.bus.emit("hit", result)
        return result

    def __repr__(self) -> str:  # pragma: no cover
        return f"<{type(self).__name__} {self.name}>"
