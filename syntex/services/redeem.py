"""Redeem a product / gift code on the account (Pluz ``check_xbox_redeem_code``).

Input: ``email:pass`` plus the code in ``modules.redeem.code`` — or a combo line
of the shape ``email:pass|CODE`` (both old builds accepted either).

Tries the modern store redeem API first, then the legacy ``redeem.microsoft.com``
endpoint. Every branch maps onto a real Status, so a failed redeem is never
reported as a success.
"""
from __future__ import annotations

import re
from typing import Optional

from ..models import Combo, Result, Status
from .base import BaseModule, Ctx
from .ms_auth import get_account_token, get_token

LOOKUP_URL = "https://buynow.production.store-web.dynamics.com/v1.0/Redeem/LookupToken/"
PREPARE_URL = (
    "https://buynow.production.store-web.dynamics.com/v1.0/Redeem/PrepareRedeem/"
    "?appId=RedeemNow&context=LookupToken"
)
LEGACY_URL = "https://redeem.microsoft.com/api/redeem"
RE_TAIL_CODE = re.compile(r"[|,;\s]([A-Z0-9]{5}(?:-[A-Z0-9]{5}){4})\s*$")


def split_code(combo: Combo, fallback: str = "") -> tuple[str, str]:
    """Return ``(clean_combo, code)``."""
    raw = combo.raw or ""
    match = RE_TAIL_CODE.search(raw)
    if match:
        return raw[: match.start()].strip(), match.group(1)
    return raw, (fallback or "").strip().upper()


class RedeemModule(BaseModule):
    name = "redeem"
    label = "Redeem code"
    description = "Redeem a 25-char product code on the account"
    icon = "🎟️"
    aliases = ("redeemcode", "claim")

    def check(self, combo: Combo, ctx: Ctx, proxy: Optional[str] = None) -> Result:
        configured = str(ctx.config.module_opts(self.name).get("code") or "")
        raw, code = split_code(combo, configured)
        if not code:
            return self.skip(combo, "no code supplied")
        combo = Combo.parse(raw, combo.source) if raw else combo

        get_account_token(ctx, combo, proxy)
        token = get_token(ctx, combo, proxy, "store")
        if not token:
            return self.skip(combo, "store token refused")
        client = ctx.client(proxy)
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Origin": "https://account.microsoft.com",
            "Referer": "https://account.microsoft.com/billing/redeem",
        }

        # 1) modern: look the token up, then let the store checkout claim it
        lookup = client.post(LOOKUP_URL, json={"token": code, "appId": "RedeemNow"}, headers=headers)
        payload = lookup.json({})
        if lookup.status == 200 and payload:
            error = str(payload.get("errorCode") or payload.get("code") or "")
            product = ((payload.get("products") or [{}])[0] or {}).get("productTitle", "")
            if error.lower().startswith(("already", "redeemed")):
                return self.result(combo, Status.EXPIRED, "code already redeemed", proxy or "",
                                   code=code, product=product or None)
            if payload.get("tokenState") in ("Used", "Invalid") or error == "InvalidToken":
                return self.result(combo, Status.INVALID, "code rejected", proxy or "", code=code)

            claim = client.post(
                PREPARE_URL,
                json={"token": code, "products": payload.get("products") or []},
                headers=headers,
            )
            if claim.status in (200, 201):
                return self.result(combo, Status.HIT, f"redeemed {product or code}", proxy or "",
                                   code=code, product=product or None, redeemed="yes")
            if claim.status in (401, 403):
                return self.result(combo, Status.EXPIRED, "session rejected", proxy or "", code=code)
            return self.result(combo, Status.ERROR, f"claim HTTP {claim.status}", proxy or "",
                               code=code, product=product or None)

        # 2) legacy endpoint
        legacy = client.post(
            LEGACY_URL,
            json={"code": code, "market": "en-US"},
            headers=headers,
        )
        legacy_payload = legacy.json({})
        message = str(legacy_payload.get("message") or legacy_payload.get("error") or "")
        if legacy.status == 200 and legacy_payload.get("success"):
            return self.result(combo, Status.HIT, "redeemed", proxy or "", code=code, redeemed="yes")
        if "already" in message.lower():
            return self.result(combo, Status.EXPIRED, "already redeemed", proxy or "", code=code)
        if legacy.status in (400, 404):
            return self.result(combo, Status.INVALID, message or "code rejected", proxy or "", code=code)
        return self.result(combo, Status.ERROR, message or f"HTTP {legacy.status}", proxy or "", code=code)
