"""Tiny thread-safe event bus — how the engine talks to CLI / GUI / bot.

Every frontend subscribes to the same events, so the Telegram bot shows the
exact same progress the GUI does.
"""
from __future__ import annotations

import queue
import threading
import time
from typing import Any, Callable, Dict, List, Optional


class EventType:
    STARTED = "started"
    PROGRESS = "progress"
    RESULT = "result"
    HIT = "hit"
    ERROR = "error"
    LOG = "log"
    FINISHED = "finished"
    CANCELLED = "cancelled"


class Event:
    __slots__ = ("type", "payload", "ts")

    def __init__(self, type_: str, payload: Any = None) -> None:
        self.type = type_
        self.payload = payload
        self.ts = time.time()

    def __repr__(self) -> str:  # pragma: no cover
        return f"<Event {self.type} {str(self.payload)[:60]}>"


Handler = Callable[[Event], None]


class EventBus:
    """Fan-out bus with optional queue consumption (for async frontends)."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._handlers: Dict[str, List[Handler]] = {}
        self._all: List[Handler] = []
        self._queue: "queue.Queue[Event]" = queue.Queue()

    # -- subscribe -------------------------------------------------------- #
    def on(self, event_type: str, handler: Handler) -> None:
        with self._lock:
            self._handlers.setdefault(event_type, []).append(handler)

    def on_any(self, handler: Handler) -> None:
        with self._lock:
            self._all.append(handler)

    def off(self, event_type: str, handler: Optional[Handler] = None) -> None:
        with self._lock:
            if handler is None:
                self._handlers.pop(event_type, None)
            else:
                handlers = self._handlers.get(event_type, [])
                if handler in handlers:
                    handlers.remove(handler)

    def clear(self) -> None:
        with self._lock:
            self._handlers.clear()
            self._all.clear()

    # -- emit ------------------------------------------------------------- #
    def emit(self, event_type: str, payload: Any = None) -> None:
        event = Event(event_type, payload)
        with self._lock:
            handlers = list(self._handlers.get(event_type, [])) + list(self._all)
        for handler in handlers:
            try:
                handler(event)
            except Exception:  # noqa: BLE001 — a bad listener must never kill a run
                pass
        try:
            self._queue.put_nowait(event)
        except Exception:
            pass

    def log(self, message: str, level: str = "info") -> None:
        self.emit(EventType.LOG, {"message": message, "level": level})

    # -- consume (async frontends) ---------------------------------------- #
    def poll(self, timeout: float = 0.0) -> Optional[Event]:
        try:
            return self._queue.get(timeout=timeout) if timeout else self._queue.get_nowait()
        except queue.Empty:
            return None

    def drain(self) -> List[Event]:
        items: List[Event] = []
        while True:
            event = self.poll()
            if event is None:
                return items
            items.append(event)


GLOBAL_BUS = EventBus()
