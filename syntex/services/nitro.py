"""Discord gift / Nitro code validator (Pluz ``check_discord_nitro``).

The input line is the **code** (``https://discord.gift/XXXX`` or bare ``XXXX``).
Useful when a checker pulls codes out of mail and you want to know which are
still unredeemed before selling them.
"""
from __future__ import annotations

import re
from typing import Optional

from ..models import Combo, Result, Status
from .base import BaseModule, Ctx

CODE_URL = (
    "https://discord.com/api/v9/entitlements/gift-codes/{code}"
    "?with_application=false&with_subscription_plan=true"
)
RE_GIFT = re.compile(r"(?:discord\.gift/|discord\.com/gifts/)?([A-Za-z0-9]{16,24})")


class NitroModule(BaseModule):
    name = "nitro"
    label = "Discord gift"
    description = "Check whether a Discord gift / Nitro code is valid and unclaimed"
    needs_password = False
    icon = "🎧"
    aliases = ("discord", "gift-code")

    def check(self, combo: Combo, ctx: Ctx, proxy: Optional[str] = None) -> Result:
        raw = (combo.raw or combo.email or "").strip()
        match = RE_GIFT.search(raw)
        if not match:
            return self.skip(combo, "not a gift code")
        code = match.group(1)

        client = ctx.client(proxy)
        response = client.get(
            CODE_URL.format(code=code),
            headers={"Accept": "application/json", "User-Agent": "Mozilla/5.0"},
        )
        if response.status == 404:
            return self.result(combo, Status.INVALID, "unknown code", proxy or "", code=code)
        if response.status == 429:
            return self.result(combo, Status.BLOCKED, "rate limited", proxy or "", code=code)
        if response.status != 200:
            return self.result(combo, Status.ERROR, f"HTTP {response.status}", proxy or "", code=code)

        payload = response.json({})
        used = bool(payload.get("redeemed") or payload.get("consumed"))
        plan = (payload.get("subscription_plan") or {}).get("name", "")
        sku = ((payload.get("subscription_plan") or {}).get("sku") or {}).get("name", "")
        expires = payload.get("expires_at") or ""

        status = Status.VALID if not used else Status.EXPIRED
        detail = f"{sku or plan or 'gift'} " + ("already redeemed" if used else "unclaimed")
        return self.result(
            combo, status, detail.strip(), proxy or "",
            code=code,
            nitro=sku or plan or None,
            redeemed="yes" if used else "no",
            expires=expires or None,
        )
