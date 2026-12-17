"""Microsoft Rewards points — Pluz ``check_rewards_orders_only`` + Void
``rewards`` merged.

Two data sources, because the dashboard has been A/B-tested for years:
  1. ``rewards.bing.com`` dashboard (``__NEXT_DATA__`` -> ``availablePoints``)
  2. the Bing flyout JSON API (``balance``)
Whichever answers first wins; points >= 1 is a HIT.

The rewards portal now runs its own MSAL OAuth session (client
9c941f7c-...).  Plain login cookies get bounced to a sign-in page, which the
old code read as "0 points".  We detect that bounce and report SKIPPED so it
does not look like a zero balance.
"""
from __future__ import annotations

import re
import time
import urllib.parse
from typing import Optional

from ..models import Combo, Result, Status
from . import extract
from .base import BaseModule, Ctx
from .ms_auth import get_account_token

DASHBOARD_URL = "https://rewards.bing.com/dashboard"
FLYOUT_URL = (
    "https://www.bing.com/rewards/panelflyout/getuserinfo"
    "?channel=BingFlyout&partnerId=BingRewards&form=ANSPA1"
)
RE_POINTS_JSON = re.compile(r'"(?:availablePoints|balance|points)"\s*:\s*"?([0-9][0-9,]{0,})"?')


def _points_from(text: str) -> int:
    best = 0
    for raw in RE_POINTS_JSON.findall(text or ""):
        try:
            value = int(raw.replace(",", ""))
        except ValueError:
            continue
        best = max(best, value)
    return best


class RewardsModule(BaseModule):
    name = "rewards"
    label = "MS Rewards"
    description = "Microsoft Rewards point balance"
    icon = "🎁"
    aliases = ("points", "bing")

    def check(self, combo: Combo, ctx: Ctx, proxy: Optional[str] = None) -> Result:
        session = get_account_token(ctx, combo, proxy)
        client = ctx.client(proxy)
        if session.cookies:
            client.set_cookies(session.cookies)

        points = 0
        source = ""
        dashboard = client.get(DASHBOARD_URL, headers={"Accept": "text/html"})
        final_url = dashboard.url or ""
        if "login.live.com" in final_url or "oauth20_authorize" in final_url:
            return self.result(combo, Status.SKIPPED, "rewards sign-in required", proxy or "")
        if dashboard.status in (403, 401):
            return self.result(combo, Status.SKIPPED, "rewards denied", proxy or "")

        if dashboard.ok:
            blob = extract.next_data(dashboard.text)
            found = extract.deep_find(blob, ("availablePoints", "balance", "points"))
            if isinstance(found, (int, float)):
                points = int(found)
                source = "dashboard"
            elif isinstance(found, str) and found.replace(",", "").isdigit():
                points = int(found.replace(",", ""))
                source = "dashboard"
            if not points:
                points = _points_from(dashboard.text)
                source = source or ("dashboard" if points else "")

        if not points:
            flyout = client.get(
                FLYOUT_URL + "&timestamp=" + urllib.parse.quote(str(time.time())),
                headers={"Accept": "application/json", "Referer": "https://www.bing.com/"},
            )
            if flyout.ok and "isRewardsUser\":true" in (flyout.text or "").replace(" ", ""):
                points = _points_from(flyout.text)
                source = source or ("flyout" if points else "")

        status = Status.HIT if points > 0 else Status.VALID
        detail = f"{points} points" if points else ("0 points" if source else "no rewards data")
        return self.result(
            combo, status, detail, proxy or "",
            points=points,
            source=source or None,
        )
