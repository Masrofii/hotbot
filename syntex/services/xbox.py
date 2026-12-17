"""Xbox profile: gamertag, XUID, gamerscore and Game Pass subscription.

Uses the XSTS token (``XBL3.0 x=<uhs>;<xsts>``) against
``profile.xboxlive.com`` and ``account.microsoft.com/services`` for the
subscription name — the same pair Void's ``xbox`` tab and Pluz's Xbox tab read.
"""
from __future__ import annotations

from typing import List, Optional

from ..models import Combo, Result, Status
from . import extract
from .account import fetch_payment
from .base import BaseModule, Ctx
from .ms_auth import get_xbox

PROFILE_URL = "https://profile.xboxlive.com/users/me/profile/settings"
SETTINGS = "Gamertag,GameDisplayPicRaw,Gamerscore,AccountTier,XboxOneRep,PreferredColor"
PRESENCE_URL = "https://presence.xboxlive.com/users/xuid({xuid})/devices"


class XboxModule(BaseModule):
    name = "xbox"
    label = "Xbox profile"
    description = "Gamertag, XUID, gamerscore and Game Pass status"
    icon = "🎮"
    aliases = ("xbl", "gamertag")

    def check(self, combo: Combo, ctx: Ctx, proxy: Optional[str] = None) -> Result:
        session, xbl = get_xbox(combo, ctx, proxy)
        client = ctx.client(proxy)
        headers = {
            "Authorization": xbl.authorization,
            "Accept": "application/json",
            "x-xbl-contract-version": "3",
        }

        profile = client.get(
            PROFILE_URL,
            params={"settings": SETTINGS, "platform": "Generic"},
            headers=headers,
        )
        settings = {}
        if profile.status == 200:
            payload = profile.json({})
            users = (payload.get("profileUsers") or [{}])[0]
            for item in users.get("settings") or []:
                settings[item.get("id", "")] = item.get("value", "")

        gamertag = settings.get("Gamertag") or xbl.gamertag
        score = settings.get("Gamerscore", "")
        tier = settings.get("AccountTier", "")

        device_count = 0
        if xbl.xuid:
            presence = client.get(
                PRESENCE_URL.format(xuid=xbl.xuid), headers=headers
            )
            if presence.status == 200:
                device_count = len(presence.json({}).get("content") or [])

        names: List[str] = []
        tx, _instr = fetch_payment(ctx, combo, proxy)
        if tx:
            subs = extract.payment_transactions(tx)["subscriptions"]
            names = [
                name for name in subs
                if any(hint in name.lower() for hint in extract.GAMEPASS_HINTS)
            ]
        gamepass = extract.gamepass_label(names)

        status = Status.HIT if gamepass else Status.VALID
        detail = gamertag or xbl.xuid or "profile ok"
        if gamepass:
            detail = f"{detail} · {gamepass}"
        return self.result(
            combo, status, detail, proxy or "",
            gamertag=gamertag or None,
            xuid=xbl.xuid or None,
            gamerscore=score or None,
            tier=tier or None,
            gamepass=gamepass or None,
            devices=device_count or None,
        )
