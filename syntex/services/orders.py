"""Payment / order history from the payment delegate API.

``paymentTransactions`` returns the same purchase list the store's billing
page shows: orders with product titles, amounts, currencies, dates and the
recurring subscriptions attached to the account.

The old ``billing/orders/list`` endpoint needs an AMC/MSAL browser session
that cookie jars no longer have (401 ReauthRequired) — the payment delegate
API only needs the PIFD token, so every cookie combo can read it again.
"""
from __future__ import annotations

from typing import Optional

from ..models import Combo, Result, Status
from . import extract
from .account import fetch_payment
from .base import BaseModule, Ctx
from .ms_auth import get_account_token, get_token


class OrdersModule(BaseModule):
    name = "orders"
    label = "Order history"
    description = "Purchase history with product titles, amounts and subscriptions"
    icon = "🧾"
    aliases = ("history", "purchases")

    def check(self, combo: Combo, ctx: Ctx, proxy: Optional[str] = None) -> Result:
        get_account_token(ctx, combo, proxy)
        token = get_token(ctx, combo, proxy, "payment")
        if not token:
            return self.result(combo, Status.VALID, "login ok, payment token refused",
                               proxy or "")

        tx, _instr = fetch_payment(ctx, combo, proxy)
        parsed = extract.payment_transactions(tx)
        rows = parsed["orders"]
        subs = parsed["subscriptions"]

        spent = sum(extract.money(row.get("amount")) for row in rows)
        status = Status.HIT if rows else Status.VALID
        titles = [row.get("product") or row.get("sku") for row in rows[:5]]
        if rows:
            detail = f"{len(rows)} order(s), {spent:.2f} total"
        else:
            detail = "no orders"

        return self.result(
            combo, status, detail, proxy or "",
            orders=len(rows) or None,
            spent=f"{spent:.2f}" if rows else None,
            items=", ".join(t for t in titles if t) or None,
            subscriptions=", ".join(subs) or None,
            last=rows[0].get("product") if rows else None,
        )
