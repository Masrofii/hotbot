"""Shared data models for every Syntex module.

Everything the engine, storage, CLI, GUI and the Telegram bot exchange is
defined here so a result produced by one frontend is identical to another.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional


# --------------------------------------------------------------------------- #
# Status vocabulary
# --------------------------------------------------------------------------- #
class Status:
    """Canonical result statuses (kept short — they end up in txt exports)."""

    VALID = "VALID"          # account works, nothing interesting found
    INVALID = "INVALID"      # bad credentials / dead session
    HIT = "HIT"              # valid + paid content (balance, game pass, mc, ...)
    EXPIRED = "EXPIRED"      # session/cookie no longer accepted
    LOCKED = "LOCKED"        # account locked / needs interaction
    BLOCKED = "BLOCKED"      # captcha / WAF / rate limited
    ERROR = "ERROR"          # transport or parse failure
    SKIPPED = "SKIPPED"      # filtered out (dupe, bad format, ...)
    UNKNOWN = "UNKNOWN"

    ALL = (VALID, INVALID, HIT, EXPIRED, LOCKED, BLOCKED, ERROR, SKIPPED, UNKNOWN)


# Statuses that mean "keep this line" when exporting.
GOOD_STATUSES = frozenset({Status.VALID, Status.HIT})


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


# --------------------------------------------------------------------------- #
# Combo
# --------------------------------------------------------------------------- #
@dataclass
class Combo:
    """A single credential line: ``email:password`` or a cookie blob."""

    email: str = ""
    password: str = ""
    raw: str = ""
    cookies: Dict[str, str] = field(default_factory=dict)
    source: str = ""

    @property
    def display(self) -> str:
        if self.email and self.password:
            return f"{self.email}:{self.password}"
        return self.email or self.raw[:120]

    @property
    def masked(self) -> str:
        if not self.email:
            return "***"
        local, _, domain = self.email.partition("@")
        keep = local[:2] if len(local) > 2 else local[:1]
        return f"{keep}{'*' * max(1, len(local) - len(keep))}@{domain}"

    def as_dict(self) -> Dict[str, Any]:
        return {
            "email": self.email,
            "password": self.password,
            "raw": self.raw,
            "cookies": len(self.cookies),
            "source": self.source,
        }

    @staticmethod
    def parse(line: str, source: str = "") -> "Combo":
        """Parse ``email:pass`` (password may contain colons)."""
        raw = (line or "").strip()
        if not raw:
            return Combo(raw="", source=source)
        email, sep, password = raw.partition(":")
        if not sep:
            return Combo(email=raw, password="", raw=raw, source=source)
        return Combo(email=email.strip(), password=password.strip(), raw=raw, source=source)


# --------------------------------------------------------------------------- #
# Result
# --------------------------------------------------------------------------- #
@dataclass
class Result:
    """One module's verdict for one combo."""

    email: str = ""
    module: str = ""
    status: str = Status.UNKNOWN
    detail: str = ""
    data: Dict[str, Any] = field(default_factory=dict)
    source: str = ""
    combo: str = ""
    proxy: str = ""
    duration: float = 0.0
    checked: str = field(default_factory=utc_now)

    # -- convenience ------------------------------------------------------ #
    @property
    def ok(self) -> bool:
        return self.status in GOOD_STATUSES

    def get(self, key: str, default: Any = None) -> Any:
        return self.data.get(key, default)

    def set(self, **kwargs: Any) -> "Result":
        self.data.update(kwargs)
        return self

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    def line(self) -> str:
        """``email:pass | STATUS | key=value ...`` — the classic hit line."""
        parts: List[str] = []
        for key in self._ordered_keys():
            value = self.data.get(key)
            if value in (None, "", [], {}):
                continue
            if isinstance(value, float):
                value = f"{value:.2f}"
            parts.append(f"{key}={value}")
        body = " | ".join(parts)
        raw = self.combo or ""
        if raw and ("\t" in raw or "\n" in raw or len(raw) > 160):
            base = self.email or raw[:80]
        else:
            base = raw or self.email
        return f"{base} | {self.status}" + (f" | {body}" if body else "")

    def _ordered_keys(self) -> List[str]:
        preferred = (
            "balance", "currency", "points", "orders", "region", "gamertag",
            "minecraft", "hypixel", "gamepass", "codes", "nitro", "devices",
            "games", "quota", "email",
        )
        keys = [k for k in preferred if k in self.data]
        keys += [k for k in self.data if k not in keys]
        return keys

    @staticmethod
    def from_dict(payload: Dict[str, Any]) -> "Result":
        payload = dict(payload or {})
        payload.setdefault("data", {})
        return Result(**{k: v for k, v in payload.items() if k in Result.__annotations__})


# --------------------------------------------------------------------------- #
# Progress event (engine -> frontends)
# --------------------------------------------------------------------------- #
@dataclass
class Progress:
    """Progress snapshot pushed to CLI/GUI/bot every ``update_interval`` s."""

    module: str = ""
    total: int = 0
    done: int = 0
    valid: int = 0
    invalid: int = 0
    errors: int = 0
    hits: int = 0
    cpm: float = 0.0
    elapsed: float = 0.0
    eta: float = 0.0
    current: str = ""
    running: bool = False
    message: str = ""

    @property
    def percent(self) -> float:
        return (self.done / self.total * 100.0) if self.total else 0.0

    @property
    def bar(self) -> str:
        filled = int(self.percent / 100 * 20)
        return "█" * filled + "░" * (20 - filled)

    def as_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class ModuleInfo:
    """Static description of a checker module (drives menus in all 3 UIs)."""

    name: str
    label: str
    description: str
    needs_password: bool = True
    needs_cookies: bool = False
    aliases: tuple = ()
    icon: str = "•"


def now_ts() -> float:
    return time.time()
