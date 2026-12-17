"""Notifications: Discord webhook + Telegram chat, batched.

Both old tools pushed every hit to a webhook the instant it landed — that is how
you get rate-limited into a 10 minute ban. Here hits are queued and flushed in
batches by a background thread (``notify.batch``).
"""
from __future__ import annotations

import queue
import threading
import time
from typing import Dict, List, Optional

from .config import NotifyConfig
from .core import HTTPClient
from .models import GOOD_STATUSES, Result, Status

RANK = {Status.INVALID: 0, Status.ERROR: 1, Status.UNKNOWN: 1, Status.SKIPPED: 1,
        Status.VALID: 2, Status.EXPIRED: 2, Status.BLOCKED: 2,
        Status.LOCKED: 2, Status.HIT: 3}


class Notifier:
    def __init__(self, config: NotifyConfig, bus=None) -> None:
        self.config = config
        self.bus = bus
        self._queue: "queue.Queue[Result]" = queue.Queue()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.sent = 0

    # -- filtering -------------------------------------------------------- #
    def wanted(self, result: Result) -> bool:
        minimum = (self.config.min_status or "HIT").upper()
        if minimum == "ALL":
            return True
        if minimum == "VALID":
            return result.status in GOOD_STATUSES
        return result.status == Status.HIT

    # -- lifecycle -------------------------------------------------------- #
    def start(self) -> None:
        if not (self.config.discord_webhook or (self.config.telegram_token and self.config.telegram_chat)):
            return
        self._thread = threading.Thread(target=self._loop, daemon=True, name="notify")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=8)
        self.flush()

    def push(self, result: Result) -> None:
        if self.wanted(result):
            self._queue.put(result)

    # -- delivery --------------------------------------------------------- #
    def _loop(self) -> None:
        batch = max(1, int(self.config.batch or 5))
        pending: List[Result] = []
        last = time.time()
        while not self._stop.is_set():
            try:
                pending.append(self._queue.get(timeout=0.5))
            except queue.Empty:
                pass
            due = len(pending) >= batch or (pending and time.time() - last > 2.0)
            if due:
                self._send(pending)
                pending = []
                last = time.time()
        if pending:
            self._send(pending)

    def flush(self) -> None:
        pending: List[Result] = []
        while True:
            try:
                pending.append(self._queue.get_nowait())
            except queue.Empty:
                break
        if pending:
            self._send(pending)

    def _send(self, results: List[Result]) -> None:
        if not results:
            return
        text = "\n".join(r.line()[:900] for r in results)
        if self.config.discord_webhook:
            self._discord(text)
        if self.config.telegram_token and self.config.telegram_chat:
            self._telegram(text)

    def _discord(self, text: str) -> None:
        payload = {
            "content": text[:1900],
            "username": self.config.discord_username or "Syntex Checker",
        }
        if self.config.discord_avatar:
            payload["avatar_url"] = self.config.discord_avatar
        try:
            with HTTPClient(None, timeout=20, retries=1) as client:
                response = client.post(self.config.discord_webhook, json=payload)
            if response.status in (200, 204):
                self.sent += 1
            elif self.bus is not None:
                self.bus.log(f"discord webhook HTTP {response.status}", "warn")
        except Exception as exc:  # noqa: BLE001
            if self.bus is not None:
                self.bus.log(f"discord webhook failed: {type(exc).__name__}", "warn")

    def _telegram(self, text: str) -> None:
        url = f"https://api.telegram.org/bot{self.config.telegram_token}/sendMessage"
        try:
            with HTTPClient(None, timeout=20, retries=1) as client:
                client.post(url, json={
                    "chat_id": self.config.telegram_chat,
                    "text": text[:4000],
                    "disable_web_page_preview": True,
                })
            self.sent += 1
        except Exception as exc:  # noqa: BLE001
            if self.bus is not None:
                self.bus.log(f"telegram push failed: {type(exc).__name__}", "warn")

    # -- one-shot (CLI ``--notify-test``) --------------------------------- #
    def test(self) -> Dict[str, object]:
        results: Dict[str, object] = {}
        if self.config.discord_webhook:
            before = self.sent
            self._discord("Syntex Checker — webhook test ✅")
            results["discord"] = "ok" if self.sent > before else "failed"
        if self.config.telegram_token and self.config.telegram_chat:
            before = self.sent
            self._telegram("Syntex Checker — telegram test ✅")
            results["telegram"] = "ok" if self.sent > before else "failed"
        return results
