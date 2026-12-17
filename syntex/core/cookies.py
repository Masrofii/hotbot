"""Cookie handling — every format the old checkers accepted, in one place.

Supports:
  * Netscape ``cookies.txt`` (with ``#HttpOnly_`` prefixes),
  * JSON exports (``[{name, value, domain}, ...]`` and ``{name: value}``),
  * raw ``k=v; k2=v2`` header strings,
  * ``email:pass`` lines (returns no cookies).

The old builds each carried their own copy of these helpers — this is the
single source of truth now.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Dict, List, Tuple

# Microsoft cookies worth remembering when we dump a session back to disk.
MS_COOKIE_NAMES = (
    "MSPPre", "MSCC", "MSPAuth", "MSPProf", "MSPSoftVis", "MSPRequ", "MSPOK",
    "ANON", "WLSSC", "RPSSecAuth", "RPSAuth", "RPSState", "WLIDTGT",
    "JWT-Scope", "JWTSession", "MSCAuth", "MSAAuth", "MSAId",
    "PPAuth", "PPLState", "SDToken", "SSID",
)

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")


# --------------------------------------------------------------------------- #
# Parsing
# --------------------------------------------------------------------------- #
def parse_netscape(text: str) -> Dict[str, str]:
    """Parse a Netscape cookie file body."""
    jar: Dict[str, str] = {}
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or (line.startswith("#") and not line.startswith("#HttpOnly_")):
            continue
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_"):]
        parts = line.split("\t")
        if len(parts) >= 7:
            name, value = parts[5], parts[6]
            if value and value != "Disabled":
                jar[name] = value
    return jar


def parse_cookie_text(text: str) -> Tuple[Dict[str, str], List[str]]:
    """Return ``(jar, original_net_scape_lines)`` for any supported format."""
    text = text or ""
    lines = [
        line for line in text.splitlines()
        if line.strip() and not line.strip().startswith("#") or line.strip().startswith("#HttpOnly_")
    ]
    jar = parse_netscape(text)
    if jar:
        return jar, lines

    stripped = text.strip()
    # JSON
    if stripped.startswith("["):
        try:
            data = json.loads(stripped)
            jar = {
                str(item.get("name")): str(item.get("value"))
                for item in data
                if isinstance(item, dict) and item.get("name") and item.get("value")
            }
            return jar, lines
        except Exception:
            pass
    if stripped.startswith("{"):
        try:
            data = json.loads(stripped)
            if "cookies" in data and isinstance(data["cookies"], (list, dict)):
                data = data["cookies"]
            if isinstance(data, dict):
                jar = {str(k): str(v) for k, v in data.items() if isinstance(v, (str, int))}
                return jar, lines
        except Exception:
            pass

    # raw header: "a=b; c=d"
    if "=" in stripped and "\t" not in stripped:
        jar = {}
        for chunk in stripped.split(";"):
            if "=" not in chunk:
                continue
            name, _, value = chunk.partition("=")
            name, value = name.strip(), value.strip()
            if name and value:
                jar[name] = value
        return jar, lines
    return {}, lines


def parse_combo(text: str) -> Tuple[str, str]:
    """``email:pass`` -> ``(email, pass)`` (password may contain colons)."""
    text = (text or "").strip()
    email, _, password = text.partition(":")
    return email.strip(), password.strip()


def email_from_cookies(jar: Dict[str, str]) -> str:
    """Best-effort email extraction from MSPPre / MSPProf."""
    for name in ("MSPPre", "MSPProf", "MSPAuth", "MSCAuth", "JSHP"):
        value = jar.get(name)
        if not value:
            continue
        decoded = value.replace("%40", "@").replace("%7c", "|")
        for part in decoded.split("|"):
            match = EMAIL_RE.search(part)
            if match:
                return match.group(0)
    return ""


def country_from_cookies(jar: Dict[str, str]) -> str:
    """MSCC is ``en-us-...``; pull the region segment."""
    mscc = jar.get("MSCC") or ""
    lang_codes = {
        "en", "hi", "zh", "fr", "de", "es", "ja", "ko", "ru", "pt", "it", "ar",
        "nl", "pl", "tr", "sv", "da", "fi", "nb", "cs", "el", "he", "hu", "id",
        "ms", "ro", "sk", "th", "uk", "vi",
    }
    candidates = [p.lower() for p in mscc.split("-") if len(p) == 2 and p.isalpha()]
    for candidate in candidates:
        if candidate not in lang_codes:
            return candidate.upper()
    return (candidates[0].upper() if candidates else "US")


def looks_like_cookies(text: str) -> bool:
    jar, _ = parse_cookie_text(text)
    return bool(jar) and any(k in jar for k in MS_COOKIE_NAMES)


def is_valid_combo(line: str) -> bool:
    email, password = parse_combo(line)
    return bool(EMAIL_RE.match(email)) and bool(password)


# --------------------------------------------------------------------------- #
# Writing
# --------------------------------------------------------------------------- #
def to_netscape(jar: Dict[str, str], domain: str = ".live.com") -> str:
    header = (
        "# Netscape HTTP Cookie File\n"
        "# Generated by Syntex Checker\n"
        "# domain\thost_only\tpath\tsecure\texpiry\tname\tvalue\n"
    )
    rows = []
    for name, value in jar.items():
        rows.append(f"{domain}\tTRUE\t/\tTRUE\t2147483647\t{name}\t{value}")
    return header + "\n".join(rows) + "\n"


def save_cookies(path: str, jar: Dict[str, str]) -> str:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(to_netscape(jar), encoding="utf-8")
    return str(target)


def load_cookies(path: str) -> Dict[str, str]:
    try:
        return parse_cookie_text(Path(path).read_text(encoding="utf-8", errors="ignore"))[0]
    except Exception:
        return {}


def fingerprint(jar: Dict[str, str]) -> str:
    """Stable hash so the same cookie file isn't checked twice."""
    import hashlib

    payload = "|".join(f"{k}={v}" for k, v in sorted(jar.items())).encode()
    return hashlib.sha256(payload).hexdigest()
