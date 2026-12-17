"""Microsoft / Xbox / Minecraft authentication.

The old builds each had their own login implementation (Pluz's
``check_microsoft_account_full``, Void's ``ms_account.go``, ThZ's Tk copy).
This is the single one:

``login_password``  email:pass  -> OAuth access token (Xbox MBI_SSL scope)
``login_cookies``   cookie jar  -> validated session + scoped tokens
``get_token``       cached, per-API access token (payment / graph / xbox / ...)
``get_account_token`` cached wrapper used by every module
``get_xbox``        MS token -> XBL user token + XSTS token + xuid
``get_minecraft``   XSTS -> Minecraft services token

Microsoft pre-authorizes only fixed (client_id, scope, redirect) triples, and
each API family has its own:
  xbox      -> RpsTicket for user.auth.xboxlive.com (XBL / XSTS / Minecraft)
  payment   -> PIFD delegate token, sent as ``MSADELEGATE1.0="..."`` to
               paymentinstruments.mp.microsoft.com
  graph     -> Graph Mail.Read bearer for /me/messages
  outlook   -> outlook.office.com MBI token (OWA / substrate)
  store     -> purchase.mp.microsoft.com MBI token

The old code asked for ``service::account.microsoft.com::MBI_SSL``, which the
service answers with ``#error=invalid_scope`` even on a perfectly valid
session — that was mis-read as "cookies expired" and every cookie combo
failed.  We now mint the right token per consumer via prompt=none.

Failures are raised as :class:`FatalError` with a human reason, so the caller
can map them straight onto ``Status.INVALID / LOCKED / BLOCKED``.
"""
from __future__ import annotations

import json
import re
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Tuple

from ..core import FatalError, HTTPClient, RateLimited, TransientError
from ..models import Combo, Status

# --------------------------------------------------------------------------- #
# Endpoints
# --------------------------------------------------------------------------- #
CLIENT_ID = "00000000402B5328"          # Xbox app / MBI_SSL
SCOPE_XBOX = "service::user.auth.xboxlive.com::MBI_SSL"
SCOPE_ACCOUNT = SCOPE_XBOX              # legacy name used by older callers
AUTHORIZE = "https://login.live.com/oauth20_authorize.srf"
REDIRECT = "https://login.live.com/oauth20_desktop.srf"
PP_SECURE = "https://login.live.com/ppsecure/post.srf"

# target -> (client_id, scope, redirect_uri)
TOKEN_TARGETS: Dict[str, Tuple[str, str, str]] = {
    "xbox": (CLIENT_ID, SCOPE_XBOX, REDIRECT),
    "payment": (
        "000000000004773A",
        "PIFD.Read PIFD.Create PIFD.Update PIFD.Delete",
        "https://account.microsoft.com/auth/complete-silent-delegate-auth",
    ),
    "graph": (
        "0000000048170EF2",
        "https://graph.microsoft.com/Mail.Read",
        REDIRECT,
    ),
    "outlook": (
        "0000000048170EF2",
        "service::outlook.office.com::MBI_SSL",
        REDIRECT,
    ),
    "substrate": (
        "0000000048170EF2",
        "https://substrate.office.com/User-Internal.ReadWrite",
        REDIRECT,
    ),
    "store": (
        "0000000048093EE3",
        "service::purchase.mp.microsoft.com::MBI_SSL",
        REDIRECT,
    ),
}

# Order in which login_cookies tries to prove the session alive.
PROBE_ORDER = ("payment", "xbox", "graph", "outlook")

# A redirect into any of these means the session cookies are dead.
DEAD_HINTS = ("login.srf", "wsignin", "ppsecure", "signup", "oauth20_authorize")

# OAuth errors that still prove the session itself authenticated.
ALIVE_ERRORS = ("interaction_required", "login_required", "consent_required")

AUTH_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.5",
    "Referer": "https://account.microsoft.com/",
}

XBL_AUTH = "https://user.auth.xboxlive.com/user/authenticate"
XSTS_AUTH = "https://xsts.auth.xboxlive.com/xsts/authorize"
MC_LOGIN = "https://api.minecraftservices.com/authentication/login_with_xbox"
MC_PROFILE = "https://api.minecraftservices.com/minecraft/profile"
MC_ENTITLEMENTS = "https://api.minecraftservices.com/entitlements/license"

# Phrases that tell us *why* a login failed.
PW_ERRORS = (
    "the password you entered is incorrect",
    "that microsoft account doesn't exist",
    "that microsoft account does not exist",
    "account doesn't exist",
    "your account may be temporarily blocked",
    "please enter your password",
    "incorrect password",
)
VERIFY_ERRORS = (
    "help us protect your account",
    "we need to verify",
    "verify your identity",
    "enter the code we sent",
    "identity verification",
    "two-step verification",
    "approve sign in request",
    "authenticator",
)
LOCK_ERRORS = (
    "your account has been locked",
    "account has been locked",
    "unusual activity",
    "suspended",
)
CHALLENGE_ERRORS = ("captcha", "prove you are human", "hcaptcha", "funcaptcha", "arkose")


@dataclass
class Session:
    """A logged-in Microsoft session."""

    email: str = ""
    access_token: str = ""
    refresh_token: str = ""
    cookies: Dict[str, str] = field(default_factory=dict)
    region: str = "US"
    # target -> access token (xbox / payment / graph / outlook / store ...)
    tokens: Dict[str, str] = field(default_factory=dict)
    # Xbox side (filled lazily)
    xbl_token: str = ""
    xsts_token: str = ""
    uhs: str = ""
    xuid: str = ""

    @property
    def ok(self) -> bool:
        return bool(self.access_token or self.cookies or self.tokens)


@dataclass
class XblSession:
    xbl_token: str = ""
    xsts_token: str = ""
    uhs: str = ""
    xuid: str = ""
    gamertag: str = ""

    @property
    def authorization(self) -> str:
        return f"XBL3.0 x={self.uhs};{self.xsts_token}"


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
_TOKEN_RE = re.compile(r"(?:access_token|accessToken)[=:]\s*[\"']?([A-Za-z0-9\-._~+/]{60,})")
_PPFT_RE = re.compile(r'name="PPFT"[^>]*value="([^"]+)"')
_URLPOST_RE = re.compile(r"urlPost:\s*'([^']+)'")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_PARAM_TOKEN_RE = re.compile(r"(?:^|[#?&])access_token=([^&#\s\"']+)")
_PARAM_ERROR_RE = re.compile(r"(?:^|[#?&])error=([^&#\s\"']+)")


def _scan_token(*texts: str) -> str:
    for text in texts:
        match = _TOKEN_RE.search(text or "")
        if match:
            return match.group(1)
    return ""


def _has(text: str, needles) -> bool:
    lowered = (text or "").lower()
    return any(n in lowered for n in needles)


def _classify_login_failure(body: str) -> Tuple[str, str]:
    """Map a login page body onto ``(status, reason)``."""
    if _has(body, PW_ERRORS):
        return Status.INVALID, "invalid credentials"
    if _has(body, LOCK_ERRORS):
        return Status.LOCKED, "account locked / suspended"
    if _has(body, VERIFY_ERRORS):
        return Status.LOCKED, "2FA / identity verification required"
    if _has(body, CHALLENGE_ERRORS):
        return Status.BLOCKED, "captcha challenge"
    return Status.INVALID, "login rejected"


def authorize_url(scope: str = SCOPE_ACCOUNT) -> str:
    params = {
        "client_id": CLIENT_ID,
        "scope": scope,
        "response_type": "token",
        "redirect_uri": REDIRECT,
        "display": "touch",
        "locale": "en",
    }
    return AUTHORIZE + "?" + urllib.parse.urlencode(params)


# --------------------------------------------------------------------------- #
# Per-target silent token mint
# --------------------------------------------------------------------------- #
def token_url(target: str, email: str = "") -> str:
    """Build the prompt=none authorize URL for ``target``."""
    client_id, scope, redirect = TOKEN_TARGETS[target]
    params = {
        "client_id": client_id,
        "response_type": "token",
        "scope": scope,
        "redirect_uri": redirect,
        "prompt": "none",
    }
    if email and target in ("graph", "outlook", "substrate"):
        params["login_hint"] = email
    return AUTHORIZE + "?" + urllib.parse.urlencode(params)


def mint_token(client: HTTPClient, target: str, email: str = "",
               max_hops: int = 10) -> Tuple[str, str]:
    """Silently mint an access token for ``target`` reusing the session cookies.

    Returns ``(token, error)`` — exactly one is non-empty.  ``error`` is the
    OAuth error string (``invalid_scope``, ``interaction_required``, ...) or a
    classifier: ``"dead"`` (bounced to the interactive sign-in page) /
    ``"no_token"`` (nothing conclusive).

    The token arrives in the *fragment* of a 302 ``Location`` (``#access_token=``)
    — we stop there and never fetch the landing page.
    """
    current = token_url(target, email)
    for _ in range(max_hops):
        resp = client.get(current, allow_redirects=False, headers=AUTH_HEADERS)
        location = resp.header("location")
        if not location:
            # A 200 page instead of a redirect: token echoed in the body or the
            # interactive sign-in form (meaning the cookies are dead).
            body = resp.text or ""
            match = _PARAM_TOKEN_RE.search(body) or _TOKEN_RE.search(body)
            if match:
                return urllib.parse.unquote(match.group(1)), ""
            err = _PARAM_ERROR_RE.search(body)
            if err:
                return "", urllib.parse.unquote(err.group(1))
            lowered = body.lower()
            if "ppft" in lowered or "loginfmt" in lowered or "sign in" in lowered:
                return "", "dead"
            return "", "no_token"
        nxt = urllib.parse.urljoin(current, location)
        token_match = _PARAM_TOKEN_RE.search(nxt)
        if token_match:
            return urllib.parse.unquote(token_match.group(1)), ""
        error_match = _PARAM_ERROR_RE.search(nxt)
        if error_match:
            return "", urllib.parse.unquote(error_match.group(1))
        if any(hint in nxt.lower() for hint in DEAD_HINTS):
            return "", "dead"
        current = nxt
    return "", "no_token"


# --------------------------------------------------------------------------- #
# Password login
# --------------------------------------------------------------------------- #
def login_password(
    combo: Combo,
    client: HTTPClient,
    scope: str = SCOPE_ACCOUNT,
) -> Session:
    """Full OAuth implicit flow: GET page -> PPFT -> POST creds -> token."""
    page = client.get(authorize_url(scope))
    body = page.text or ""

    ppft_match = _PPFT_RE.search(body)
    urlpost_match = _URLPOST_RE.search(body)
    if not ppft_match or not urlpost_match:
        if _has(body, CHALLENGE_ERRORS):
            raise FatalError("captcha challenge")
        if "access_token" in body:
            token = _scan_token(body, page.url)
            if token:
                return Session(email=combo.email, access_token=token,
                               cookies=client.cookie_dict(), tokens={"xbox": token})
        raise FatalError("login page layout changed (no PPFT)")

    data = {
        "i13": "0",
        "login": combo.email,
        "loginfmt": combo.email,
        "type": "11",
        "LoginOptions": "1",
        "lrt": "",
        "lrtPartition": "",
        "hisRegion": "",
        "hisScaleUnit": "",
        "passwd": combo.password,
        "ps": "2",
        "psRNGCDefaultType": "",
        "psRNGCEntropy": "",
        "psRNGCSLK": "",
        "canary": "",
        "ctx": "",
        "hpgrequestid": "",
        "PPFT": ppft_match.group(1),
        "PPSX": "Passp",
        "i19": "13540",
    }

    response = client.post(
        urlpost_match.group(1),
        data=data,
        allow_redirects=False,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Origin": "https://login.live.com",
            "Referer": page.url or authorize_url(scope),
        },
    )

    location = response.header("location")
    token = _scan_token(location, response.text, response.url)
    if token:
        return Session(email=combo.email, access_token=token,
                       cookies=client.cookie_dict(), tokens={"xbox": token})

    # Not a redirect yet: either an error page, or a JS bounce.
    if location:
        follow = client.get(location)
        token = _scan_token(follow.url, follow.text)
        if token:
            return Session(email=combo.email, access_token=token,
                           cookies=client.cookie_dict(), tokens={"xbox": token})
        status, reason = _classify_login_failure(follow.text)
        raise FatalError(reason if status == Status.INVALID else status + ": " + reason)

    status, reason = _classify_login_failure(response.text)
    if status == Status.BLOCKED:
        raise RateLimited(reason)
    raise FatalError(reason if status == Status.INVALID else f"{status}: {reason}")


# --------------------------------------------------------------------------- #
# Cookie login
# --------------------------------------------------------------------------- #
def login_cookies(jar: Dict[str, str], client: HTTPClient, email: str = "",
                  scope: Optional[str] = None) -> Session:
    """Reuse an existing cookie jar (Netscape / JSON / header dump).

    A jar is valid when the silent (prompt=none) OAuth request mints a token.
    Previously this asked for ``service::account.microsoft.com::MBI_SSL``,
    which Microsoft rejects with ``invalid_scope`` on *valid* sessions too —
    every cookie combo was then reported as "cookies expired".
    """
    if not jar:
        raise FatalError("empty cookie jar")
    client.set_cookies(jar)
    who = email or _guess_email(jar)

    tokens: Dict[str, str] = {}
    errors: Dict[str, str] = {}
    for target in PROBE_ORDER:
        token, err = mint_token(client, target, who)
        if token:
            tokens[target] = token
            break
        errors[target] = err or "no_token"
        if err == "dead":
            break

    if not tokens:
        if any(err == "dead" for err in errors.values()):
            raise FatalError("cookies expired")
        if any(err in ALIVE_ERRORS for err in errors.values()):
            raise FatalError(f"{Status.LOCKED}: session needs verification")
        raise FatalError("cookies expired")

    primary = tokens.get("payment") or tokens.get("xbox") or next(iter(tokens.values()))
    return Session(email=who, access_token=primary, cookies=dict(jar), tokens=tokens)


def _guess_email(jar: Dict[str, str]) -> str:
    for name in ("MSPPre", "MSPProf", "MSPAuth", "MSCAuth", "JSHP"):
        value = jar.get(name) or ""
        decoded = value.replace("%40", "@").replace("%7c", "|")
        match = _EMAIL_RE.search(decoded)
        if match:
            return match.group(0)
    return ""


# --------------------------------------------------------------------------- #
# Xbox + Minecraft
# --------------------------------------------------------------------------- #
XSTS_ERRORS = {
    "2148916233": "no Xbox profile on this account",
    "2148916235": "Xbox Live not available in this region",
    "2148916236": "account needs adult verification",
    "2148916237": "account needs adult verification",
    "2148916238": "child account (needs family approval)",
    "2148916229": "account banned from Xbox Live",
}


def xbox_authenticate(session: Session, client: HTTPClient,
                      rps_token: str = "") -> XblSession:
    """MS token -> XBL user token -> XSTS token (cached on the session)."""
    if session.xsts_token and session.uhs:
        return XblSession(
            xbl_token=session.xbl_token,
            xsts_token=session.xsts_token,
            uhs=session.uhs,
            xuid=session.xuid,
        )

    ticket = rps_token or (session.tokens or {}).get("xbox") or session.access_token
    if not ticket:
        raise FatalError("no Xbox RPS token for this session")

    xbl = client.post(
        XBL_AUTH,
        json={
            "Properties": {
                "AuthMethod": "RPS",
                "SiteName": "user.auth.xboxlive.com",
                "RpsTicket": ticket,
            },
            "RelyingParty": "http://auth.xboxlive.com",
            "TokenType": "JWT",
        },
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "x-xbl-contract-version": "1",
        },
    )
    payload = xbl.json({})
    if xbl.status != 200 or not payload.get("Token"):
        raise FatalError(f"XBL auth failed (HTTP {xbl.status})")
    xbl_token = payload["Token"]
    claims = (payload.get("DisplayClaims") or {}).get("xui") or [{}]
    uhs = claims[0].get("uhs", "")

    xsts = client.post(
        XSTS_AUTH,
        json={
            "Properties": {"SandboxId": "RETAIL", "UserTokens": [xbl_token]},
            "RelyingParty": "http://xboxlive.com",
            "TokenType": "JWT",
        },
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "x-xbl-contract-version": "1",
        },
    )
    xsts_payload = xsts.json({})
    if xsts.status != 200 or not xsts_payload.get("Token"):
        err = str(xsts_payload.get("XErr", ""))
        reason = XSTS_ERRORS.get(err, f"XSTS failed (HTTP {xsts.status})")
        raise FatalError(reason)
    xsts_token = xsts_payload["Token"]
    xsts_claims = (xsts_payload.get("DisplayClaims") or {}).get("xui") or [{}]
    uhs = xsts_claims[0].get("uhs") or uhs
    xuid = xsts_claims[0].get("xid", "")

    session.xbl_token, session.xsts_token = xbl_token, xsts_token
    session.uhs, session.xuid = uhs, xuid
    return XblSession(xbl_token=xbl_token, xsts_token=xsts_token, uhs=uhs, xuid=xuid)


def minecraft_login(xbl: XblSession, client: HTTPClient) -> str:
    """XSTS -> Minecraft services bearer token."""
    response = client.post(
        MC_LOGIN,
        json={"identityToken": xbl.authorization},
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    payload = response.json({})
    token = payload.get("access_token", "")
    if not token:
        if response.status in (401, 403):
            # The XSTS token is fine, the account simply does not own Minecraft.
            raise FatalError("minecraft not owned")
        err = str(payload.get("error", "")) or f"HTTP {response.status}"
        raise FatalError(f"Minecraft login failed: {err}")
    return token


# --------------------------------------------------------------------------- #
# Cached wrappers used by modules
# --------------------------------------------------------------------------- #
def _cache_key(combo: Combo) -> str:
    return combo.raw or combo.email


def _open_client(ctx, combo: Combo, proxy: Optional[str],
                 cookies: Optional[Dict[str, str]] = None) -> HTTPClient:
    jar = cookies or combo.cookies or None
    if jar:
        return ctx.client(proxy, cookies=jar)
    return ctx.client(proxy)


def get_account_token(ctx, combo: Combo, proxy: Optional[str] = None) -> Session:
    key = "ms:" + _cache_key(combo)
    cached = ctx.auth.get(key)
    if cached is not None:
        return cached

    client = _open_client(ctx, combo, proxy)
    if combo.cookies and not combo.password:
        session = login_cookies(combo.cookies, client, combo.email)
    elif combo.password:
        session = login_password(combo, client)
    else:
        raise FatalError("no password and no cookies")
    return ctx.auth.put(key, session)


def get_token(ctx, combo: Combo, proxy: Optional[str] = None,
              target: str = "payment") -> str:
    """Return a cached, scoped access token for ``target`` ("" if refused)."""
    key = f"tok:{target}:" + _cache_key(combo)
    cached = ctx.auth.get(key)
    if cached is not None:
        return cached

    session = get_account_token(ctx, combo, proxy)
    token = (session.tokens or {}).get(target, "")
    if not token:
        client = _open_client(ctx, combo, proxy, cookies=session.cookies or None)
        token, _err = mint_token(client, target, session.email or combo.email)
        if token:
            session.tokens[target] = token
    if token:
        ctx.auth.put(key, token)
    return token


def get_xbox(combo: Combo, ctx, proxy: Optional[str] = None) -> Tuple[Session, XblSession]:
    session = get_account_token(ctx, combo, proxy)
    key = "xbl:" + _cache_key(combo)
    cached = ctx.auth.get(key)
    if cached is not None:
        return session, cached
    rps = get_token(ctx, combo, proxy, "xbox")
    if not rps:
        rps = (session.tokens or {}).get("xbox") or ""
    if not rps:
        raise FatalError("no Xbox token for this session")
    client = _open_client(ctx, combo, proxy, cookies=session.cookies or None)
    xbl = xbox_authenticate(session, client, rps)
    return session, ctx.auth.put(key, xbl)


def get_minecraft(combo: Combo, ctx, proxy: Optional[str] = None) -> Tuple[XblSession, str]:
    _, xbl = get_xbox(combo, ctx, proxy)
    key = "mc:" + _cache_key(combo)
    cached = ctx.auth.get(key)
    if cached is not None:
        return xbl, cached
    client = _open_client(ctx, combo, proxy)
    token = minecraft_login(xbl, client)
    return xbl, ctx.auth.put(key, token)
