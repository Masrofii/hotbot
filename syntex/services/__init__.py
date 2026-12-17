"""Checker registry — every frontend reads this, nothing else.

``REGISTRY`` is ordered on purpose: the cheap, high-signal checks come first so
``syntex run all`` produces a useful hits file even if you Ctrl-C early.
"""
from __future__ import annotations

from typing import Dict, List, Optional

from ..models import ModuleInfo
from .base import AuthCache, BaseModule, Ctx
from .account import AccountModule
from .balance import BalanceModule
from .ban import BanModule
from .gift import GiftModule
from .inbox import InboxModule
from .minecraft import MinecraftModule
from .nitro import NitroModule
from .orders import OrdersModule
from .redeem import RedeemModule
from .rewards import RewardsModule
from .xbox import XboxModule
from .xboxcodes import XboxCodesModule

_MODULES: List[BaseModule] = [
    AccountModule(),
    BalanceModule(),
    OrdersModule(),
    XboxCodesModule(),
    RewardsModule(),
    MinecraftModule(),
    XboxModule(),
    BanModule(),
    InboxModule(),
    NitroModule(),
    RedeemModule(),
    GiftModule(),
]

REGISTRY: Dict[str, BaseModule] = {module.name: module for module in _MODULES}

# account-only modules (email:pass), code-only modules (raw lines)
ACCOUNT_MODULES = [m for m in _MODULES if m.needs_password]
CODE_MODULES = [m for m in _MODULES if not m.needs_password]


def module_names() -> List[str]:
    return [m.name for m in _MODULES]


def get(name: str) -> Optional[BaseModule]:
    """Resolve a module name, alias or label (case-insensitive)."""
    key = (name or "").strip().lower()
    if not key:
        return None
    if key in REGISTRY:
        return REGISTRY[key]
    for module in _MODULES:
        if key in [a.lower() for a in module.aliases]:
            return module
        if key == module.label.lower():
            return module
    return None


def resolve(names) -> List[BaseModule]:
    """Turn ``["all", "balance"]`` into module objects (deduped, ordered)."""
    if isinstance(names, str):
        names = [names]
    picked: List[BaseModule] = []
    for name in names or []:
        key = (name or "").strip().lower()
        if key in ("all", "*", ""):
            for module in _MODULES:
                if module not in picked:
                    picked.append(module)
            continue
        module = get(name)
        if module is not None and module not in picked:
            picked.append(module)
    return picked


def infos() -> List[ModuleInfo]:
    return [m.info for m in _MODULES]


def table() -> str:
    """Plain-text module table used by CLI / bot / GUI."""
    rows = [("name", "what it does", "input")]
    for module in _MODULES:
        rows.append((
            module.name,
            module.label + " — " + module.description,
            "code" if not module.needs_password else ("cookies/email:pass" if module.needs_cookies else "email:pass"),
        ))
    widths = [max(len(str(row[i])) for row in rows) for i in range(3)]
    out = []
    for index, row in enumerate(rows):
        line = "  ".join(str(row[i]).ljust(widths[i]) for i in range(3))
        out.append(line)
        if index == 0:
            out.append("  ".join("-" * widths[i] for i in range(3)))
    return "\n".join(out)


__all__ = [
    "REGISTRY", "AuthCache", "BaseModule", "Ctx", "ACCOUNT_MODULES", "CODE_MODULES",
    "module_names", "get", "resolve", "infos", "table",
    "AccountModule", "BalanceModule", "OrdersModule", "XboxCodesModule",
    "RewardsModule", "MinecraftModule", "XboxModule", "BanModule", "InboxModule",
    "NitroModule", "RedeemModule", "GiftModule",
]
