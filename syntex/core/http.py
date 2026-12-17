"""HTTP layer.

One client abstraction used by every checker:
  * prefers ``curl_cffi`` (real Chrome TLS fingerprint — Microsoft blocks
    plain ``requests`` fingerprints on some endpoints),
  * falls back to ``requests`` when curl_cffi is unavailable,
  * retries transient failures with exponential backoff,
  * raises :class:`ProxyDeadError` so the engine can rotate the proxy instead
    of burning the whole run on a dead exit node.
"""
from __future__ import annotations

import random
import time
from typing import Any, Dict, Optional

try:  # preferred
    from curl_cffi import requests as _curl_requests
    HAS_CURL = True
except Exception:  # pragma: no cover
    _curl_requests = None
    HAS_CURL = False

try:
    import requests as _requests
except Exception:  # pragma: no cover
    _requests = None

from ..config import USER_AGENT


# --------------------------------------------------------------------------- #
# Exceptions
# --------------------------------------------------------------------------- #
class SyntexError(Exception):
    """Base error."""


class ProxyDeadError(SyntexError):
    """Exit node is unusable -> engine should rotate and retry."""


class TransientError(SyntexError):
    """Temporary failure (5xx, timeout, reset) -> retry same proxy."""


class FatalError(SyntexError):
    """Credentials are wrong / account dead -> stop, no retry."""


class CaptchaRequired(SyntexError):
    """Challenge encountered and no solver configured."""


class RateLimited(SyntexError):
    """429 / throttling detected."""


PROXY_ERROR_HINTS = (
    "proxy", "tunnel", "connect tunnel failed", "socks", "connection refused",
    "failed to connect", "timed out connecting", "could not resolve proxy",
    "407", "502 bad gateway",
)

TRANSIENT_HINTS = (
    "timed out", "timeout", "connection reset", "connection aborted",
    "remote end closed", "temporarily unavailable", "502", "503", "504",
    "eof occurred", "ssl", "recv failure",
)


def classify_error(exc: BaseException) -> str:
    text = f"{type(exc).__name__}: {exc}".lower()
    if any(h in text for h in PROXY_ERROR_HINTS):
        return "proxy"
    if any(h in text for h in TRANSIENT_HINTS):
        return "transient"
    return "unknown"


# --------------------------------------------------------------------------- #
# Response wrapper (normalizes curl_cffi / requests)
# --------------------------------------------------------------------------- #
class Response:
    __slots__ = ("status", "text", "headers", "url", "cookies", "_raw")

    def __init__(self, raw: Any):
        self._raw = raw
        self.status = int(getattr(raw, "status_code", 0) or 0)
        try:
            self.text = raw.text if isinstance(raw.text, str) else (raw.content or b"").decode(
                "utf-8", "ignore"
            )
        except Exception:
            self.text = ""
        self.headers = {str(k).lower(): v for k, v in dict(getattr(raw, "headers", {}) or {}).items()}
        self.url = str(getattr(raw, "url", "") or "")
        self.cookies = getattr(raw, "cookies", None)

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 400

    def json(self, default: Any = None) -> Any:
        import json

        try:
            return json.loads(self.text)
        except Exception:
            return default if default is not None else {}

    def header(self, name: str, default: str = "") -> str:
        return str(self.headers.get(name.lower(), default) or "")

    def __repr__(self) -> str:  # pragma: no cover
        return f"<Response {self.status} {self.url[:60]}>"


# --------------------------------------------------------------------------- #
# Client
# --------------------------------------------------------------------------- #
class HTTPClient:
    """Thin, retry-aware, proxy-aware HTTP client."""

    def __init__(
        self,
        proxy: Optional[str] = None,
        *,
        timeout: int = 25,
        retries: int = 3,
        backoff: float = 1.5,
        verify: bool = False,
        impersonate: str = "chrome124",
        user_agent: str = USER_AGENT,
        accept_language: str = "en-US,en;q=0.9",
        headers: Optional[Dict[str, str]] = None,
        cookies: Optional[Dict[str, str]] = None,
        logger=None,
    ) -> None:
        self.proxy = proxy
        self.timeout = timeout
        self.retries = max(0, retries)
        self.backoff = backoff
        self.verify = verify
        self.impersonate = impersonate
        self.logger = logger
        self._ua = user_agent
        self._lang = accept_language
        self._extra_headers = dict(headers or {})
        self._session = self._build_session()
        if cookies:
            self.set_cookies(cookies)

    # -- session ---------------------------------------------------------- #
    def _build_session(self):
        if HAS_CURL:
            kwargs: Dict[str, Any] = {
                "impersonate": self.impersonate,
                "timeout": self.timeout,
            }
            if self.proxy:
                kwargs["proxies"] = {"http": self.proxy, "https": self.proxy}
            try:
                session = _curl_requests.Session(**kwargs)
            except TypeError:  # older curl_cffi
                session = _curl_requests.Session()
                if self.proxy:
                    session.proxies = {"http": self.proxy, "https": self.proxy}
            self._engine = "curl"
        elif _requests is not None:
            session = _requests.Session()
            if self.proxy:
                session.proxies = {"http": self.proxy, "https": self.proxy}
            self._engine = "requests"
        else:  # pragma: no cover
            raise SyntexError("No HTTP engine available: pip install curl_cffi requests")
        session.headers.update(self._default_headers())
        return session

    def _default_headers(self) -> Dict[str, str]:
        headers = {
            "User-Agent": self._ua,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": self._lang,
            "Connection": "keep-alive",
            "Upgrade-Insecure-Requests": "1",
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "none",
            "Sec-Fetch-User": "?1",
        }
        headers.update(self._extra_headers)
        return headers

    # -- cookies ---------------------------------------------------------- #
    def set_cookies(self, cookies: Dict[str, str], domains: Optional[tuple] = None) -> None:
        domains = domains or (".live.com", ".login.live.com", ".microsoft.com")
        for name, value in (cookies or {}).items():
            if value in (None, "", "Disabled"):
                continue
            for domain in domains:
                try:
                    self._session.cookies.set(name, value, domain=domain)
                except Exception:
                    pass

    def cookie_dict(self) -> Dict[str, str]:
        try:
            jar = self._session.cookies
            return {c.name: c.value for c in jar.jar if getattr(c, "value", None)}
        except Exception:
            try:
                return dict(self._session.cookies)
            except Exception:
                return {}

    def cookie_string(self) -> str:
        return "; ".join(f"{k}={v}" for k, v in self.cookie_dict().items())

    # -- requests --------------------------------------------------------- #
    def request(self, method: str, url: str, **kwargs) -> Response:
        kwargs.setdefault("timeout", self.timeout)
        kwargs.setdefault("allow_redirects", kwargs.pop("allow_redirects", True))
        if "verify" not in kwargs:
            kwargs["verify"] = self.verify
        headers = kwargs.pop("headers", None)
        if headers:
            merged = dict(self._extra_headers)
            merged.update(headers)
            kwargs["headers"] = merged

        last_exc: Optional[BaseException] = None
        for attempt in range(self.retries + 1):
            try:
                raw = self._session.request(method.upper(), url, **kwargs)
                response = Response(raw)
                if response.status == 429:
                    raise RateLimited(f"429 on {url}")
                if response.status in (502, 503, 504):
                    raise TransientError(f"http {response.status} on {url}")
                return response
            except RateLimited:
                raise
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                kind = classify_error(exc)
                if kind == "proxy":
                    raise ProxyDeadError(f"{type(exc).__name__}: {str(exc)[:90]}") from exc
                if attempt >= self.retries:
                    break
                sleep_for = self.backoff ** attempt + random.uniform(0, 0.4)
                if self.logger:
                    self.logger(
                        f"retry {attempt + 1}/{self.retries} {method.upper()} {url[:70]} "
                        f"in {sleep_for:.1f}s ({type(exc).__name__})"
                    )
                time.sleep(sleep_for)
        raise TransientError(f"{type(last_exc).__name__}: {str(last_exc)[:120] if last_exc else 'unknown'}")

    def get(self, url: str, **kwargs) -> Response:
        return self.request("GET", url, **kwargs)

    def post(self, url: str, **kwargs) -> Response:
        return self.request("POST", url, **kwargs)

    def head(self, url: str, **kwargs) -> Response:
        kwargs.setdefault("allow_redirects", False)
        return self.request("HEAD", url, **kwargs)

    # -- misc ------------------------------------------------------------- #
    def close(self) -> None:
        try:
            self._session.close()
        except Exception:
            pass

    def __enter__(self) -> "HTTPClient":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def __repr__(self) -> str:  # pragma: no cover
        return f"<HTTPClient {self._engine} proxy={bool(self.proxy)}>"


def build_client(opts: Dict[str, Any], proxy: Optional[str] = None, **overrides) -> HTTPClient:
    """Build a client from a :class:`GeneralConfig`-shaped dict."""
    opts = dict(opts or {})
    opts.update(overrides)
    return HTTPClient(
        proxy,
        timeout=int(opts.get("timeout", 25)),
        retries=int(opts.get("retries", 3)),
        backoff=float(opts.get("retry_backoff", 1.5)),
        verify=bool(opts.get("verify_ssl", False)),
        impersonate=str(opts.get("impersonate", "chrome124")),
        user_agent=str(opts.get("user_agent", USER_AGENT)),
        accept_language=str(opts.get("accept_language", "en-US,en;q=0.9")),
        headers=opts.get("headers") or None,
        cookies=opts.get("cookies") or None,
    )
