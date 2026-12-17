"""Core primitives: HTTP, cookies, proxy, captcha, events, pacing."""

from .http import (  # noqa: F401
    HTTPClient,
    Response,
    SyntexError,
    ProxyDeadError,
    TransientError,
    FatalError,
    CaptchaRequired,
    RateLimited,
    build_client,
    classify_error,
)
from .events import EventBus, Event, EventType, GLOBAL_BUS  # noqa: F401
from .proxy import ProxyPool, ProxyExhausted  # noqa: F401
from .ratelimit import RateLimiter, Pacer, TokenBucket  # noqa: F401
from .captcha import get_solver, CaptchaError  # noqa: F401

__all__ = [
    "HTTPClient", "Response", "SyntexError", "ProxyDeadError", "TransientError",
    "FatalError", "CaptchaRequired", "RateLimited", "build_client", "classify_error",
    "EventBus", "Event", "EventType", "GLOBAL_BUS",
    "ProxyPool", "ProxyExhausted", "RateLimiter", "Pacer", "TokenBucket",
    "get_solver", "CaptchaError",
]
