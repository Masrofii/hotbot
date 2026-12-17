"""Xbox enforcement / ban status.

Two signals, both free to fetch after an XSTS token:
  * XSTS error codes (banned sandbox, no profile, child account),
  * ``enforcement.xbox.com`` account standing for the XUID.
Void's ``xbox`` tab shows "GOOD / WARNING / BANNED"; this returns the same three
words in ``data['standing']``.
"""
from __future__ import annotations

from typing import Optional

from ..models import Combo, Result, Status
from .base import BaseModule, Ctx
from .ms_auth import XSTS_ERRORS, FatalError, get_xbox

ENFORCEMENT_URL = "https://enforcement.xbox.com/en-US/home/getEnforcementHistory?xuid={xuid}"
STANDING_URL = "https://enforcement.xbox.com/en-US/home/getReputation?xuid={xuid}"


class BanModule(BaseModule):
    name = "ban"
    label = "Ban / standing"
    description = "Xbox Live enforcement status and ban history"
    icon = "🚫"
    aliases = ("standing", "enforcement")

    def check(self, combo: Combo, ctx: Ctx, proxy: Optional[str] = None) -> Result:
        try:
            _, xbl = get_xbox(combo, ctx, proxy)
        except FatalError as exc:
            message = str(exc)
            if "banned" in message.lower():
                return self.result(combo, Status.HIT, message, proxy or "", standing="BANNED")
            if any(code in message for code in XSTS_ERRORS):
                return self.result(combo, Status.VALID, message, proxy or "", standing="UNKNOWN")
            raise

        client = ctx.client(proxy)
        headers = {
            "Authorization": xbl.authorization,
            "Accept": "application/json",
            "x-xbl-contract-version": "2",
        }

        history = []
        standing = "GOOD"
        if xbl.xuid:
            response = client.get(ENFORCEMENT_URL.format(xuid=xbl.xuid), headers=headers)
            payload = response.json({})
            rows = payload.get("enforcementHistory") or payload.get("EnforcementHistory") or []
            for row in rows if isinstance(rows, list) else []:
                if isinstance(row, dict):
                    history.append(
                        f"{row.get('startDate', '')} {row.get('enforcementType', '')}".strip()
                    )
            if history:
                standing = "BANNED" if any("suspend" in h.lower() for h in history) else "WARNING"

            reputation = client.get(STANDING_URL.format(xuid=xbl.xuid), headers=headers)
            rep_payload = reputation.json({})
            rep = str(rep_payload.get("reputation") or rep_payload.get("Reputation") or "")
            if "bad" in rep.lower() or "avoid" in rep.lower():
                standing = "WARNING" if standing == "GOOD" else standing

        status = Status.HIT if standing == "BANNED" else Status.VALID
        return self.result(
            combo, status,
            f"standing: {standing}" + (f" ({len(history)} record(s))" if history else ""),
            proxy or "",
            standing=standing,
            bans=len(history) or None,
            history="; ".join(history[:5]) or None,
            xuid=xbl.xuid or None,
        )
