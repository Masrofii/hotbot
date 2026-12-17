"""Regex extractors for Microsoft's HTML/JSON endpoints.

Microsoft returns the same data as (a) a JSON body, (b) a JSON blob embedded in
an HTML page, or (c) a JS-rendered page with inline state. Every old build had
slightly different regexes and silently dropped fields; here they live in one
place and are unit-tested.
"""
from __future__ import annotations

import html
import json
import re
from typing import Any, Dict, List, Optional

RE_CURRENCY = re.compile(r'"currency"\s*:\s*"([A-Z]{3})"')
RE_BALANCE = re.compile(r'"balance"\s*:\s*"?([0-9][0-9,._]*)"?')
RE_DISPLAY = re.compile(r'"displayName"\s*:\s*"([^"]{2,120})"')
RE_OFFER_ID = re.compile(r'"offerId"\s*:\s*"([^"]{4,80})"')
RE_ORDER_ID = re.compile(r'"orderId"\s*:\s*"([^"]{1,80})"')
RE_SKU = re.compile(r'"sku(?:Id)?"\s*:\s*"([^"]{1,60})"')
RE_AMOUNT = re.compile(r'"amount"\s*:\s*"?([0-9]+(?:\.[0-9]{1,2})?)"?')
RE_GIFT_CODE = re.compile(r'"giftCode"\s*:\s*"([A-Z0-9\-]{8,40})"')
RE_DATE = re.compile(r'"(?:orderDate|date)"\s*:\s*"([0-9T:\-\.Z]{8,32})"')
RE_GTAG = re.compile(r'"gamertag"\s*:\s*"([^"]{1,20})"')
RE_XUID = re.compile(r'"xuid"\s*:\s*"([0-9]{5,20})"')
RE_POINTS = re.compile(r'"(?:balance|points|availablePoints)"\s*:\s*"?([0-9][0-9,]{2,})"?')
RE_NEXT_DATA = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)

GAMEPASS_HINTS = ("game pass", "gamepass", "pc game pass", "ultimate", "xbox live gold")
BLOCKED_HTML_HINTS = (
    "access denied", "you don't have permission", "sign in to your account",
    "javascript is required",
)


def text_of(body: str) -> str:
    return html.unescape(body or "")


def money(value: Any) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    raw = str(value or "").replace(",", "").replace("_", "").strip()
    try:
        return float(raw)
    except ValueError:
        return 0.0


def first(regex: re.Pattern, body: str, default: str = "") -> str:
    match = regex.search(body or "")
    return match.group(1) if match else default


def balance(body: str) -> tuple[str, str]:
    """Return ``(amount, currency)`` — amount is ``""`` when absent."""
    body = text_of(body)
    amount = first(RE_BALANCE, body)
    currency = first(RE_CURRENCY, body)
    if amount:
        amount = f"{money(amount):.2f}"
    return amount, currency


def subscriptions(body: str) -> List[str]:
    """Product names that look like Game Pass / Gold."""
    body = text_of(body)
    names: List[str] = []
    for name in RE_DISPLAY.findall(body):
        lowered = name.lower()
        if any(hint in lowered for hint in GAMEPASS_HINTS) and name not in names:
            names.append(name)
    return names


def gamepass_label(names: List[str]) -> str:
    for name in names:
        if "ultimate" in name.lower():
            return name
    return names[0] if names else ""


def offers(body: str, limit: int = 40) -> List[str]:
    """``offerId|displayName`` pairs from the store catalogue."""
    body = text_of(body)
    ids = RE_OFFER_ID.findall(body)
    names = RE_DISPLAY.findall(body)
    out: List[str] = []
    for index, offer_id in enumerate(ids[:limit]):
        name = names[index] if index < len(names) else ""
        out.append(f"{offer_id}|{name}" if name else offer_id)
    return out


def orders(body: str, limit: int = 100) -> List[Dict[str, str]]:
    """Parse ``billing/orders/list`` — real JSON first, regex fallback."""
    body = text_of(body)
    try:
        payload = json.loads(body)
    except Exception:
        payload = None
    if isinstance(payload, dict) and isinstance(payload.get("orders"), list):
        rows: List[Dict[str, str]] = []
        for item in payload["orders"][:limit]:
            info = item.get("productInfo") or {}
            items = item.get("items") or []
            title = ""
            code = ""
            for product in items:
                title = title or str(product.get("localTitle") or "")
                code = code or str(product.get("giftCode") or "")
            rows.append({
                "order_id": str(item.get("orderId") or ""),
                "sku": str(info.get("skuId") or info.get("productId") or ""),
                "amount": str(item.get("orderAmount") or ""),
                "date": str(item.get("orderDate") or ""),
                "product": title,
                "gift_code": code,
            })
        return rows

    ids = RE_ORDER_ID.findall(body)
    skus = RE_SKU.findall(body)
    amounts = RE_AMOUNT.findall(body)
    dates = RE_DATE.findall(body)
    codes = RE_GIFT_CODE.findall(body)
    rows = []
    for index, order_id in enumerate(ids[:limit]):
        rows.append({
            "order_id": order_id,
            "sku": skus[index] if index < len(skus) else "",
            "amount": amounts[index] if index < len(amounts) else "",
            "date": dates[index] if index < len(dates) else "",
            "product": "",
            "gift_code": codes[index] if index < len(codes) else "",
        })
    return rows


def gift_codes(body: str) -> List[str]:
    return list(dict.fromkeys(RE_GIFT_CODE.findall(text_of(body))))


def next_data(body: str) -> Dict[str, Any]:
    match = RE_NEXT_DATA.search(body or "")
    if not match:
        return {}
    try:
        return json.loads(match.group(1))
    except Exception:
        return {}


def deep_find(node: Any, keys: tuple, default: Any = None) -> Any:
    """Depth-first search for the first key present in ``keys``."""
    if isinstance(node, dict):
        for key in keys:
            if key in node and node[key] not in (None, "", [], {}):
                return node[key]
        for value in node.values():
            found = deep_find(value, keys)
            if found not in (None, "", [], {}):
                return found
    elif isinstance(node, list):
        for value in node:
            found = deep_find(value, keys)
            if found not in (None, "", [], {}):
                return found
    return default


def looks_blocked(body: str) -> bool:
    lowered = (body or "").lower()
    return any(hint in lowered for hint in BLOCKED_HTML_HINTS)


def region_from_url(url: str) -> str:
    match = re.search(r"account\.microsoft\.com/([a-z]{2})(?:/|$)", url or "")
    return match.group(1).upper() if match else ""


# --------------------------------------------------------------------------- #
# paymentinstruments.mp.microsoft.com payloads (PIFD delegate APIs)
# --------------------------------------------------------------------------- #
STORED_VALUE_TYPES = ("stored_value", "microsoft_account", "microsoft_balance")
CARD_TYPES = ("visa", "mc", "mastercard", "amex", "american express", "discover", "jcb", "diners")


def _json_or(payload: Any, default: Any) -> Any:
    if isinstance(payload, str):
        try:
            return json.loads(payload)
        except Exception:
            return default
    return payload if payload is not None else default


def payment_transactions(payload: Any) -> Dict[str, Any]:
    """Parse ``paymentTransactions`` JSON.

    Returns ``{"orders": [...], "subscriptions": [...]}``.  Order rows carry
    order_id / product / amount / currency / date / state / sku / country;
    subscriptions are the recurring plans (title).
    """
    data = _json_or(payload, {})
    if not isinstance(data, dict):
        data = {}

    rows: List[Dict[str, str]] = []
    for order in data.get("orders") or []:
        if not isinstance(order, dict):
            continue
        items = [i for i in (order.get("orderLineItems") or []) if isinstance(i, dict)]
        titles = [str(i.get("description") or "") for i in items if i.get("description")]
        title = str(order.get("description") or "").strip() or (titles[0] if titles else "")
        rows.append({
            "order_id": str(order.get("orderId") or ""),
            "product": title,
            "items": ", ".join(titles),
            "amount": str(order.get("amount") or ""),
            "currency": str(order.get("currency") or ""),
            "date": str(order.get("orderedDate") or order.get("orderDate") or ""),
            "state": str(order.get("orderState") or ""),
            "sku": str((items[0] if items else {}).get("skuId") or ""),
            "country": str(order.get("country") or ""),
            "piid": str(order.get("piid") or ""),
        })

    subs: List[str] = []
    for sub in data.get("subscriptions") or []:
        if not isinstance(sub, dict):
            continue
        title = str(sub.get("title") or sub.get("name") or "").strip()
        state = str(sub.get("recurrenceState") or "").lower()
        if title and state not in ("cancelled", "expired") and title not in subs:
            subs.append(title)
    return {"orders": rows, "subscriptions": subs}


def payment_instruments(payload: Any) -> Dict[str, Any]:
    """Parse ``paymentInstrumentsEx`` JSON -> balance / currency / cards.

    * stored_value instruments -> wallet balance (summed)
    * active credit/debit cards -> ``cards`` (display name + last4)
    """
    data = _json_or(payload, [])
    if isinstance(data, dict):
        items = data.get("paymentInstruments") or data.get("responses") or []
    else:
        items = data or []

    balance = 0.0
    currency = ""
    cards: List[str] = []
    card_rows: List[Dict[str, str]] = []
    for inst in items:
        if not isinstance(inst, dict):
            continue
        pm = inst.get("paymentMethod") or {}
        det = inst.get("details") or {}
        ptype = str(pm.get("paymentMethodType") or "").lower()
        status = str(inst.get("status") or "").lower()

        if ptype in STORED_VALUE_TYPES:
            balance += money(det.get("balance"))
            currency = currency or str(det.get("currency") or "").upper()
            continue

        family = str(pm.get("paymentMethodFamily") or "").lower()
        display = str((pm.get("display") or {}).get("name") or "").strip()
        is_card = family == "credit_card" or ptype in CARD_TYPES or "card" in display.lower()
        if not is_card or status not in ("", "active"):
            continue
        last4 = str(det.get("lastFourDigits") or "")
        label = display or ptype.title() or "card"
        card_row = {
            "type": label,
            "last4": last4,
            "expiry": f"{det.get('expiryMonth', '')}/{det.get('expiryYear', '')}".strip("/"),
            "holder": str(det.get("accountHolderName") or ""),
        }
        card_rows.append(card_row)
        cards.append(f"{label} ****{last4}" if last4 else label)

    amount = f"{balance:.2f}" if balance else ""
    return {
        "balance": amount,
        "currency": currency,
        "cards": cards,
        "card_rows": card_rows,
        "card_count": len(cards),
    }
