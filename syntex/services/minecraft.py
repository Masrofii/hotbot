"""Minecraft Java / Bedrock check.

Flow (identical in Pluz and Void):
  MS token -> XBL -> XSTS -> ``login_with_xbox`` -> owner token
  -> ``/minecraft/profile``   (name, uuid, skins)
  -> ``/entitlements/license`` (Java / Bedrock / Game Pass entitlements)

``profile`` 200 = owns Java.  ``entitlements`` items tell which edition.
"""
from __future__ import annotations

from typing import Optional

from ..models import Combo, Result, Status
from .base import BaseModule, Ctx
from .ms_auth import MC_ENTITLEMENTS, MC_PROFILE, FatalError, get_minecraft


class MinecraftModule(BaseModule):
    name = "minecraft"
    label = "Minecraft"
    description = "Minecraft profile, UUID and Java/Bedrock entitlements"
    icon = "🟩"
    aliases = ("mc", "mine")

    def check(self, combo: Combo, ctx: Ctx, proxy: Optional[str] = None) -> Result:
        try:
            _, token = get_minecraft(combo, ctx, proxy)
        except FatalError as exc:
            if "minecraft not owned" in str(exc).lower():
                return self.result(combo, Status.VALID, "no Minecraft on account",
                                   proxy or "", minecraft="none")
            raise
        client = ctx.client(proxy)
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}

        profile = client.get(MC_PROFILE, headers=headers)
        if profile.status == 404:
            return self.result(combo, Status.VALID, "no Minecraft profile", proxy or "",
                               minecraft="none")
        if profile.status in (401, 403):
            raise FatalError("minecraft token rejected")

        data = profile.json({})
        name = data.get("name", "")
        uuid = data.get("id", "")
        skin = ""
        for skin_entry in data.get("skins") or []:
            if skin_entry.get("state") == "ACTIVE" and skin_entry.get("url"):
                skin = skin_entry["url"]
                break

        editions = []
        entitlements = client.get(MC_ENTITLEMENTS, headers=headers)
        if entitlements.status == 200:
            payload = entitlements.json({})
            for item in payload.get("items") or []:
                label = item.get("name", "")
                if label and label not in editions:
                    editions.append(label)

        if not editions and name:
            editions = ["product_minecraft"]

        java = any("java" in e.lower() or e == "product_minecraft" for e in editions)
        bedrock = any("bedrock" in e.lower() or "game_pass" in e.lower() for e in editions)

        status = Status.HIT if name else Status.VALID
        detail = f"{name} ({uuid[:8]}…)" if name else "license only"
        return self.result(
            combo, status, detail, proxy or "",
            minecraft=name or None,
            uuid=uuid or None,
            editions=", ".join(editions) or None,
            java="yes" if java else None,
            bedrock="yes" if bedrock else None,
            skin=skin or None,
        )
