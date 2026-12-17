"""Captcha solvers — one interface, every provider the old builds shipped.

Supported:
  * ``capsolver``    (reCAPTCHA v2/v3, hCaptcha, Turnstile, FunCaptcha)
  * ``anticaptcha``  (anti-captcha.com)
  * ``capmonster``   (capmonster.cloud)
  * ``yescaptcha``
  * ``ddddocr``      (local OCR — image captchas only)

Usage::

    solver = get_solver(config.captcha)
    token = solver.solve_recaptcha(site_key, page_url)
"""
from __future__ import annotations

import base64
import time
from typing import Any, Dict, Optional

from ..config import CaptchaConfig

TASKS = {
    "recaptcha_v2": "ReCaptchaV2TaskProxyless",
    "recaptcha_v3": "ReCaptchaV3TaskProxyless",
    "hcaptcha": "HCaptchaTaskProxyless",
    "turnstile": "AntiTurnstileTaskProxyLess",
    "funcaptcha": "FunCaptchaTaskProxyless",
}


class CaptchaError(Exception):
    """Solver failed or is not configured."""


class BaseSolver:
    name = "base"

    def __init__(self, config: CaptchaConfig, logger=None) -> None:
        self.config = config
        self.logger = logger or (lambda *_: None)

    # -- public ----------------------------------------------------------- #
    def solve_recaptcha(self, site_key: str, page_url: str, *, version: int = 2,
                        action: str = "verify") -> str:
        raise NotImplementedError

    def solve_hcaptcha(self, site_key: str, page_url: str) -> str:
        raise NotImplementedError

    def solve_turnstile(self, site_key: str, page_url: str) -> str:
        raise NotImplementedError

    def solve_image(self, image_bytes: bytes) -> str:
        raise NotImplementedError

    # -- helpers ---------------------------------------------------------- #
    def _require_key(self) -> str:
        if not self.config.api_key:
            raise CaptchaError(f"{self.name}: no api key configured")
        return self.config.api_key

    def _sleep(self, seconds: float = 3.0) -> None:
        time.sleep(seconds)


class _JsonSolver(BaseSolver):
    """Shared createTask/getTaskResult flow (all the paid providers)."""

    create_url = ""
    result_url = ""

    def _http(self):
        from .http import HTTPClient

        return HTTPClient(None, timeout=60, retries=2)

    def _create(self, payload: Dict[str, Any]) -> str:
        payload = dict(payload)
        payload["clientKey"] = self._require_key()
        with self._http() as client:
            response = client.post(self.create_url, json=payload)
            data = response.json({})
        if data.get("errorId"):
            raise CaptchaError(f"{self.name}: {data.get('errorCode')} {data.get('errorDescription', '')}")
        task_id = data.get("taskId") or data.get("task_id")
        if not task_id:
            raise CaptchaError(f"{self.name}: no task id in response")
        return str(task_id)

    def _poll(self, task_id: str) -> str:
        deadline = time.time() + self.config.timeout
        while time.time() < deadline:
            self._sleep(self.config.retries and 3 or 3)
            with self._http() as client:
                response = client.post(
                    self.result_url,
                    json={"clientKey": self.config.api_key, "taskId": task_id},
                )
                data = response.json({})
            if data.get("errorId"):
                raise CaptchaError(f"{self.name}: {data.get('errorCode')}")
            solution = data.get("solution") or {}
            token = (
                solution.get("gRecaptchaResponse")
                or solution.get("token")
                or solution.get("text")
            )
            if token:
                return str(token)
        raise CaptchaError(f"{self.name}: solve timeout")


class CapSolverSolver(_JsonSolver):
    name = "capsolver"
    create_url = "https://api.capsolver.com/createTask"
    result_url = "https://api.capsolver.com/getTaskResult"

    def _task(self, kind: str, website_url: str, website_key: str, **extra) -> str:
        payload = {
            "task": {
                "type": TASKS[kind],
                "websiteURL": website_url,
                "websiteKey": website_key,
                **extra,
            }
        }
        return self._poll(self._create(payload))

    def solve_recaptcha(self, site_key: str, page_url: str, *, version: int = 2,
                        action: str = "verify") -> str:
        kind = "recaptcha_v3" if version == 3 else "recaptcha_v2"
        return self._task(kind, page_url, site_key)

    def solve_hcaptcha(self, site_key: str, page_url: str) -> str:
        return self._task("hcaptcha", page_url, site_key)

    def solve_turnstile(self, site_key: str, page_url: str) -> str:
        return self._task("turnstile", page_url, site_key)


class AntiCaptchaSolver(_JsonSolver):
    name = "anticaptcha"
    create_url = "https://api.anti-captcha.com/createTask"
    result_url = "https://api.anti-captcha.com/getTaskResult"

    def _task(self, task: Dict[str, Any]) -> str:
        return self._poll(self._create({"task": task}))

    def solve_recaptcha(self, site_key: str, page_url: str, *, version: int = 2,
                        action: str = "verify") -> str:
        task = {
            "type": "RecaptchaV3TaskProxyless" if version == 3 else "NoCaptchaTaskProxyless",
            "websiteURL": page_url,
            "websiteKey": site_key,
        }
        if version == 3:
            task["pageAction"] = action
        return self._task(task)

    def solve_hcaptcha(self, site_key: str, page_url: str) -> str:
        return self._task(
            {"type": "HCaptchaTaskProxyless", "websiteURL": page_url, "websiteKey": site_key}
        )

    def solve_turnstile(self, site_key: str, page_url: str) -> str:
        return self._task(
            {"type": "TurnstileTaskProxyless", "websiteURL": page_url, "websiteKey": site_key}
        )


class CapMonsterSolver(AntiCaptchaSolver):
    name = "capmonster"
    create_url = "https://api.capmonster.cloud/createTask"
    result_url = "https://api.capmonster.cloud/getTaskResult"


class YesCaptchaSolver(_JsonSolver):
    name = "yescaptcha"
    create_url = "https://api.yescaptcha.com/createTask"
    result_url = "https://api.yescaptcha.com/getTaskResult"

    def _task(self, task: Dict[str, Any]) -> str:
        return self._poll(self._create({"task": task}))

    def solve_recaptcha(self, site_key: str, page_url: str, *, version: int = 2,
                        action: str = "verify") -> str:
        return self._task(
            {
                "type": "NoCaptchaTaskProxyless" if version == 2 else "RecaptchaV3TaskProxyless",
                "websiteURL": page_url,
                "websiteKey": site_key,
            }
        )

    def solve_hcaptcha(self, site_key: str, page_url: str) -> str:
        return self._task(
            {"type": "HCaptchaTaskProxyless", "websiteURL": page_url, "websiteKey": site_key}
        )


class DdddOcrSolver(BaseSolver):
    """Local, free OCR for image captchas (no API key needed)."""

    name = "ddddocr"

    def __init__(self, config: CaptchaConfig, logger=None) -> None:
        super().__init__(config, logger)
        self._ocr = None

    def _engine(self):
        if self._ocr is None:
            try:
                import ddddocr  # type: ignore
            except Exception as exc:  # pragma: no cover
                raise CaptchaError(f"ddddocr not installed: {exc}") from exc
            self._ocr = ddddocr.DdddOcr(show_ad=False)
        return self._ocr

    def solve_image(self, image_bytes: bytes) -> str:
        return str(self._engine().classification(image_bytes))

    def solve_recaptcha(self, site_key: str, page_url: str, *, version: int = 2,
                        action: str = "verify") -> str:
        raise CaptchaError("ddddocr only solves image captchas")

    def solve_hcaptcha(self, site_key: str, page_url: str) -> str:
        raise CaptchaError("ddddocr only solves image captchas")


_SOLVERS = {
    "capsolver": CapSolverSolver,
    "anticaptcha": AntiCaptchaSolver,
    "anti-captcha": AntiCaptchaSolver,
    "capmonster": CapMonsterSolver,
    "yescaptcha": YesCaptchaSolver,
    "ddddocr": DdddOcrSolver,
}


def get_solver(config: Optional[CaptchaConfig], logger=None) -> Optional[BaseSolver]:
    """Return a solver instance, or ``None`` when captcha is disabled."""
    if not config or not config.provider:
        return None
    cls = _SOLVERS.get(config.provider.strip().lower())
    if not cls:
        raise CaptchaError(f"unknown captcha provider: {config.provider}")
    if cls is not DdddOcrSolver and not config.api_key:
        raise CaptchaError(f"{config.provider}: api key missing")
    return cls(config, logger)


def solve_image_b64(image_b64: str, config: Optional[CaptchaConfig], logger=None) -> str:
    solver = get_solver(config, logger)
    if not solver:
        raise CaptchaError("captcha solving disabled")
    return solver.solve_image(base64.b64decode(image_b64))
