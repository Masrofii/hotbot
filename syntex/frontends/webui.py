"""Syntex Studio — the modern GUI frontend.

A single-page app served from ``127.0.0.1`` and opened in your browser:

    python main.py gui            # -> http://127.0.0.1:8733/?t=…
    python main.py gui --port 9000 --no-browser

Why a local web UI instead of tkinter: the checker needs a real interface
(drag & drop folders, live tables, filters, RTL) and tkinter can't draw one.
Everything is stdlib — no Flask, no Qt, no 80 MB dependency — and the app is
bound to loopback with a per-run token, so nothing leaves the machine.
"""
from __future__ import annotations

import base64
import json
import mimetypes
import queue
import secrets
import socket
import threading
import time
import webbrowser
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, urlparse

from ..config import Config, base_dir, data_dir
from ..core import GLOBAL_BUS, EventType
from ..core.sources import ScanResult, describe, human_size, scan_path, scan_uploads
from ..models import Combo, Progress, Result, Status
from ..services import infos, resolve
from ..version import APP_NAME, __version__

MAX_RESULTS = 5000
MAX_LOGS = 1500
DEFAULT_PORT = 8733
HOST = "127.0.0.1"


# --------------------------------------------------------------------------- #
# Application state (one per process, shared by every request thread)
# --------------------------------------------------------------------------- #
class AppState:
    def __init__(self, config: Optional[Config] = None) -> None:
        self.config = config or Config.load()
        self.lock = threading.RLock()
        self.combos: List[Combo] = []
        self.items: List[Dict[str, Any]] = []
        self.buckets: Dict[str, List[Combo]] = {}
        self.results: "deque[Dict[str, Any]]" = deque(maxlen=MAX_RESULTS)
        self.logs: "deque[Dict[str, Any]]" = deque(maxlen=MAX_LOGS)
        self.subscribers: List["queue.Queue[Dict[str, Any]]"] = []
        self.engine = None
        self.worker: Optional[threading.Thread] = None
        self.running = False
        self.started_at = 0.0
        self.stats: Dict[str, Any] = {
            "total": 0, "done": 0, "valid": 0, "invalid": 0, "hits": 0,
            "errors": 0, "skipped": 0, "cpm": 0.0, "elapsed": 0.0, "eta": 0.0,
        }
        self.duplicates = 0
        self.skipped_lines = 0
        self._source_seq = 0
        GLOBAL_BUS.on_any(self._on_event)
        self.log(f"{APP_NAME} {__version__} ready", "ok")

    # -- logging / broadcast ---------------------------------------------- #
    def log(self, message: str, level: str = "info") -> None:
        entry = {"t": time.strftime("%H:%M:%S"), "m": str(message), "l": level}
        self.logs.append(entry)
        self.publish({"type": "log", "payload": entry})

    def publish(self, event: Dict[str, Any]) -> None:
        dead: List["queue.Queue[Dict[str, Any]]"] = []
        for sub in list(self.subscribers):
            try:
                sub.put_nowait(event)
            except Exception:
                dead.append(sub)
        for sub in dead:
            if sub in self.subscribers:
                self.subscribers.remove(sub)

    def subscribe(self) -> "queue.Queue[Dict[str, Any]]":
        sub: "queue.Queue[Dict[str, Any]]" = queue.Queue()
        self.subscribers.append(sub)
        return sub

    def _on_event(self, event) -> None:
        if event.type == EventType.PROGRESS:
            progress: Progress = event.payload
            with self.lock:
                self.stats.update({
                    "total": progress.total, "done": progress.done,
                    "valid": progress.valid, "invalid": progress.invalid,
                    "hits": progress.hits, "errors": progress.errors,
                    "cpm": round(progress.cpm, 1), "elapsed": round(progress.elapsed, 1),
                    "eta": round(progress.eta, 1),
                })
            self.publish({"type": "progress", "payload": self.stats})
        elif event.type == EventType.RESULT:
            result: Result = event.payload
            payload = {
                "email": result.email or (result.combo or "")[:80],
                "combo": (result.combo or "")[:200],
                "module": result.module,
                "status": result.status,
                "detail": (result.detail or "")[:300],
                "duration": result.duration,
                "source": result.source,
                "data": {k: v for k, v in (result.data or {}).items() if k != "token"},
            }
            self.results.appendleft(payload)
            self.publish({"type": "result", "payload": payload})
        elif event.type == EventType.LOG:
            payload = event.payload or {}
            self.log(payload.get("message", ""), payload.get("level", "info"))
        elif event.type in (EventType.FINISHED, EventType.CANCELLED):
            with self.lock:
                self.running = False
                stats = dict(event.payload or {})
                self.stats.update({k: stats.get(k, self.stats.get(k, 0)) for k in
                                   ("total", "done", "valid", "invalid", "hits",
                                    "errors", "skipped", "elapsed", "cpm")})
            self.publish({"type": "finished", "payload": self.stats})

    # -- sources ----------------------------------------------------------- #
    def add_scan(self, scan: ScanResult) -> Dict[str, Any]:
        with self.lock:
            for item in scan.items:
                self._source_seq += 1
                entry = item.as_dict()
                entry["id"] = f"src{self._source_seq}"
                self.items.append(entry)
                self.buckets[entry["id"]] = list(item.combos)
            self._rebuild()
            self.duplicates += scan.duplicates
            self.skipped_lines += scan.skipped
        self.publish({"type": "sources", "payload": self.sources_payload()})
        return {"added": len(scan.combos), "duplicates": scan.duplicates,
                "skipped": scan.skipped, "items": [i.as_dict() for i in scan.items]}

    def _rebuild(self) -> None:
        """Recompute the combo list from the surviving sources (dedupe kept)."""
        from ..core.sources import combo_key

        merged: List[Combo] = []
        seen = set()
        for item in self.items:
            for combo in self.buckets.get(item["id"], []):
                key = combo_key(combo)
                if key in seen:
                    continue
                seen.add(key)
                merged.append(combo)
        self.combos = merged

    def sources_payload(self) -> Dict[str, Any]:
        with self.lock:
            summary = describe(self.combos)
            return {
                "items": [{k: v for k, v in i.items() if k != "combos"} for i in self.items],
                "summary": summary,
                "duplicates": self.duplicates,
                "skipped": self.skipped_lines,
            }

    def remove_source(self, source_id: str) -> None:
        with self.lock:
            self.items = [i for i in self.items if i.get("id") != source_id]
            self.buckets.pop(source_id, None)
            self._rebuild()
        self.publish({"type": "sources", "payload": self.sources_payload()})

    def clear_sources(self) -> None:
        with self.lock:
            self.combos.clear()
            self.items.clear()
            self.buckets.clear()
            self.duplicates = 0
            self.skipped_lines = 0
        self.publish({"type": "sources", "payload": self.sources_payload()})

    # -- run --------------------------------------------------------------- #
    def start(self, modules: List[str], threads: int = 0,
              proxy_file: str = "", proxy_enabled: Optional[bool] = None) -> Dict[str, Any]:
        if self.running:
            return {"ok": False, "error": "already running"}
        if not self.combos:
            return {"ok": False, "error": "add a combo file or folder first"}
        selected = resolve(modules or ["all"])
        if not selected:
            return {"ok": False, "error": "no such module"}

        self.config.general.threads = int(threads or self.config.general.threads)
        if proxy_file:
            self.config.proxy.file = proxy_file
        if proxy_enabled is not None:
            self.config.proxy.enabled = bool(proxy_enabled)

        from ..engine import Engine

        with self.lock:
            self.results.clear()
            self.stats.update({"total": 0, "done": 0, "valid": 0, "invalid": 0,
                               "hits": 0, "errors": 0, "skipped": 0,
                               "cpm": 0.0, "elapsed": 0.0, "eta": 0.0})
            self.running = True
            self.started_at = time.time()
        self.engine = Engine(self.config)
        combos = list(self.combos)
        names = [m.name for m in selected]
        jobs = len(combos) * len(names)
        self.log(f"start · {len(combos)} inputs × {len(names)} module(s) = {jobs} jobs "
                 f"· {self.config.general.threads} threads", "ok")
        self.publish({"type": "started", "payload": {"total": jobs, "modules": names,
                                                    "combos": len(combos)}})

        engine = self.engine

        def _run() -> None:
            try:
                engine.run(selected, combos, threads=self.config.general.threads)
            except Exception as exc:  # noqa: BLE001
                self.log(f"engine error: {type(exc).__name__}: {exc}", "error")
            finally:
                with self.lock:
                    self.running = False
                self.publish({"type": "finished", "payload": self.stats})

        self.worker = threading.Thread(target=_run, daemon=True, name="syntex-engine")
        self.worker.start()
        return {"ok": True, "jobs": jobs}

    def stop(self) -> None:
        if self.engine:
            self.engine.cancel()
            self.log("stop requested — finishing in-flight jobs", "warn")

    # -- snapshot ---------------------------------------------------------- #
    def snapshot(self) -> Dict[str, Any]:
        with self.lock:
            return {
                "app": {"name": APP_NAME, "version": __version__},
                "running": self.running,
                "stats": dict(self.stats),
                "results": list(self.results)[:400],
                "logs": list(self.logs)[-400:],
                "modules": [
                    {"name": m.name, "label": m.label, "desc": m.description,
                     "icon": m.icon, "cookies": m.needs_cookies,
                     "password": m.needs_password, "aliases": list(m.aliases)}
                    for m in infos()
                ],
                "sources": self.sources_payload(),
                "settings": self.settings_payload(),
            }

    def settings_payload(self) -> Dict[str, Any]:
        g = self.config.general
        return {
            "threads": g.threads, "timeout": g.timeout, "retries": g.retries,
            "delay_min": g.delay_min, "delay_max": g.delay_max,
            "output_dir": g.output_dir, "resume": g.resume,
            "proxy_enabled": self.config.proxy.enabled,
            "proxy_file": self.config.proxy.file,
            "webhook": self.config.notify.discord_webhook,
            "telegram_token": self.config.notify.telegram_token,
            "telegram_chat": self.config.notify.telegram_chat,
            "hits_path": str(Path(g.output_dir) / (g.hits_file or "hits.txt")),
        }

    def save_settings(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        g = self.config.general
        p = self.config.proxy
        n = self.config.notify
        for key, attr, cast in (
            ("threads", "threads", int), ("timeout", "timeout", int),
            ("retries", "retries", int), ("delay_min", "delay_min", float),
            ("delay_max", "delay_max", float), ("output_dir", "output_dir", str),
        ):
            if key in payload and payload[key] not in (None, ""):
                try:
                    setattr(g, attr, cast(payload[key]))
                except (TypeError, ValueError):
                    pass
        if "resume" in payload:
            g.resume = bool(payload["resume"])
        if "proxy_enabled" in payload:
            p.enabled = bool(payload["proxy_enabled"])
        if "proxy_file" in payload:
            p.file = str(payload["proxy_file"] or "")
        if "webhook" in payload:
            n.discord_webhook = str(payload["webhook"] or "")
        if "telegram_token" in payload:
            n.telegram_token = str(payload["telegram_token"] or "")
        if "telegram_chat" in payload:
            n.telegram_chat = str(payload["telegram_chat"] or "")
        g.clamp()
        path = self.config.save()
        self.log(f"settings saved → {path.name}", "ok")
        return {"ok": True, "settings": self.settings_payload()}

    def export_text(self, kind: str = "hits") -> str:
        with self.lock:
            results = list(self.results)
        if kind == "hits":
            results = [r for r in results if r["status"] in (Status.HIT, Status.VALID)]
        elif kind in ("valid", "invalid"):
            results = [r for r in results if r["status"].lower() == kind]
        if not results:
            return ""
        return "\n".join(f"{r['combo'] or r['email']} | {r['module']} | {r['status']}"
                         + (f" | {r['detail']}" if r["detail"] else "")
                         for r in results) + "\n"


# --------------------------------------------------------------------------- #
# HTTP layer
# --------------------------------------------------------------------------- #
class Handler(BaseHTTPRequestHandler):
    server_version = f"SyntexStudio/{__version__}"
    state: AppState
    token: str

    # -- plumbing ---------------------------------------------------------- #
    def log_message(self, fmt: str, *args) -> None:  # noqa: D401 - silence console
        return

    def _authorized(self, query: Dict[str, List[str]]) -> bool:
        if query.get("t", [""])[0] == self.token:
            return True
        return self.headers.get("X-Token") == self.token

    def _send(self, code: int, body: bytes, ctype: str = "application/json",
              extra: Optional[Dict[str, str]] = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, payload: Any, code: int = 200) -> None:
        self._send(code, json.dumps(payload, ensure_ascii=False).encode("utf-8"))

    def _body(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    # -- routes ------------------------------------------------------------ #
    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        path = parsed.path

        if path in ("/", "/index.html"):
            if not self._authorized(query):
                self._send(403, b"open the URL printed in your terminal", "text/plain; charset=utf-8")
                return
            self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
            return

        if path == "/favicon.ico":
            self._send(204, b"")
            return

        if not self._authorized(query):
            self._json({"ok": False, "error": "unauthorized"}, 403)
            return

        if path == "/api/state":
            self._json({"ok": True, "state": self.state.snapshot()})
            return

        if path == "/api/events":
            self._stream()
            return

        if path == "/api/export":
            kind = (query.get("kind", ["hits"])[0] or "hits").lower()
            text = self.state.export_text(kind)
            if not text:
                self._send(404, b"nothing to export yet", "text/plain; charset=utf-8")
                return
            name = f"syntex-{kind}-{time.strftime('%Y%m%d-%H%M%S')}.txt"
            self._send(200, text.encode("utf-8"), "text/plain; charset=utf-8",
                       {"Content-Disposition": f'attachment; filename="{name}"'})
            return

        if path == "/api/modules":
            self._json({"ok": True, "modules": self.state.snapshot()["modules"]})
            return

        self._json({"ok": False, "error": "not found"}, 404)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if not self._authorized(parse_qs(parsed.query)):
            self._json({"ok": False, "error": "unauthorized"}, 403)
            return
        payload = self._body()
        route = parsed.path

        try:
            if route == "/api/add-paths":
                paths = payload.get("paths") or []
                if isinstance(paths, str):
                    paths = [p.strip() for p in paths.splitlines() if p.strip()]
                if not paths:
                    self._json({"ok": False, "error": "no path given"}, 400)
                    return
                total = 0
                errors: List[str] = []
                for item in paths:
                    scan = scan_path(item)
                    result = self.state.add_scan(scan)
                    total += result["added"]
                    for entry in result["items"]:
                        if entry.get("error"):
                            errors.append(f"{entry['name']}: {entry['error']}")
                self._json({"ok": True, "added": total, "errors": errors,
                            "sources": self.state.sources_payload()})
                return

            if route == "/api/upload":
                files = payload.get("files") or []
                if not files:
                    self._json({"ok": False, "error": "nothing uploaded"}, 400)
                    return
                scan = scan_uploads(files)
                result = self.state.add_scan(scan)
                self._json({"ok": True, "added": result["added"],
                            "duplicates": result["duplicates"],
                            "sources": self.state.sources_payload()})
                return

            if route == "/api/remove-source":
                self.state.remove_source(str(payload.get("id") or ""))
                self._json({"ok": True, "sources": self.state.sources_payload()})
                return

            if route == "/api/clear-sources":
                self.state.clear_sources()
                self._json({"ok": True, "sources": self.state.sources_payload()})
                return

            if route == "/api/run":
                modules = payload.get("modules") or ["all"]
                result = self.state.start(
                    modules,
                    threads=int(payload.get("threads") or 0),
                    proxy_file=str(payload.get("proxy_file") or ""),
                    proxy_enabled=payload.get("proxy_enabled"),
                )
                self._json(result, 200 if result.get("ok") else 400)
                return

            if route == "/api/stop":
                self.state.stop()
                self._json({"ok": True})
                return

            if route == "/api/settings":
                self._json(self.state.save_settings(payload))
                return

            if route == "/api/pick":
                # native folder/file dialog on the machine running the server
                self._json(self._pick(payload))
                return
        except Exception as exc:  # noqa: BLE001
            self.state.log(f"api error: {type(exc).__name__}: {exc}", "error")
            self._json({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, 500)
            return

        self._json({"ok": False, "error": "not found"}, 404)

    # -- helpers ----------------------------------------------------------- #
    def _pick(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Native dialog — only when tkinter exists on this machine."""
        kind = str(payload.get("kind") or "folder")
        try:
            import tkinter as tk
            from tkinter import filedialog
        except Exception:
            return {"ok": False, "error": "no native dialog here — paste the path instead"}
        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        try:
            if kind == "folder":
                path = filedialog.askdirectory(title="Select a folder with combos / cookies")
            else:
                path = filedialog.askopenfilename(
                    title="Select a combo file",
                    filetypes=[("Combo / cookie files", "*.txt *.json *.zip *.csv"),
                               ("All files", "*.*")],
                )
        finally:
            root.destroy()
        return {"ok": bool(path), "path": path or ""}

    def _stream(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        sub = self.state.subscribe()
        try:
            self.wfile.write(b": connected\n\n")
            self.wfile.flush()
            while True:
                try:
                    event = sub.get(timeout=20)
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    continue
                chunk = f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
                self.wfile.write(chunk.encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            if sub in self.state.subscribers:
                self.state.subscribers.remove(sub)


class Studio(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def free_port(preferred: int = DEFAULT_PORT) -> int:
    for port in [preferred, 0]:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind((HOST, port))
                return sock.getsockname()[1]
            except OSError:
                continue
    return preferred


def main(port: int = DEFAULT_PORT, open_browser: bool = True) -> int:
    state = AppState(Config.load())
    token = secrets.token_urlsafe(18)
    Handler.state = state
    Handler.token = token
    chosen = free_port(port)
    server = Studio((HOST, chosen), Handler)
    url = f"http://{HOST}:{chosen}/?t={token}"

    print(f"\n  {APP_NAME} {__version__} — studio")
    print(f"  {url}")
    print("  (Ctrl+C to stop)\n")
    state.log(f"studio listening on {HOST}:{chosen}", "ok")

    if open_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever(poll_interval=0.3)
    except KeyboardInterrupt:
        print("\n  stopped")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())


# --------------------------------------------------------------------------- #
# The page (HTML + CSS + JS, no build step, no CDN needed)
# --------------------------------------------------------------------------- #
PAGE = r"""<!DOCTYPE html>
<html lang="en" dir="ltr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>Syntex Studio</title>
<style>
:root{
  --bg:#06070c; --bg2:#0a0c14; --surface:#0e1119; --surface2:#131826;
  --line:rgba(255,255,255,.07); --line-strong:rgba(255,255,255,.13);
  --fg:#e8ecf5; --fg-dim:#8b93a7; --fg-mute:#5b6377;
  --violet:#7c5cff; --cyan:#22d3ee; --green:#34d399; --red:#f87171;
  --amber:#fbbf24; --pink:#f472b6;
  --grad:linear-gradient(120deg,#7c5cff 0%,#22d3ee 100%);
  --grad-soft:linear-gradient(120deg,rgba(124,92,255,.16),rgba(34,211,238,.12));
  --r:16px; --r-sm:11px;
  --shadow:0 24px 70px -20px rgba(0,0,0,.85);
  --font:"Inter",-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,"Helvetica Neue",Arial,"Noto Sans Arabic","Tahoma",sans-serif;
  --mono:"JetBrains Mono","SF Mono",ui-monospace,Consolas,"Courier New",monospace;
}
*{box-sizing:border-box;margin:0;padding:0}
html,body{height:100%}
body{
  background:var(--bg); color:var(--fg); font-family:var(--font); font-size:14px;
  -webkit-font-smoothing:antialiased; overflow:hidden;
}
body::before{
  content:""; position:fixed; inset:0; pointer-events:none; z-index:0;
  background:
    radial-gradient(900px 500px at 12% -10%, rgba(124,92,255,.20), transparent 60%),
    radial-gradient(800px 480px at 92% 8%, rgba(34,211,238,.13), transparent 62%),
    radial-gradient(700px 500px at 50% 110%, rgba(244,114,182,.07), transparent 60%);
}
body::after{
  content:""; position:fixed; inset:0; pointer-events:none; z-index:0; opacity:.35;
  background-image:linear-gradient(rgba(255,255,255,.022) 1px,transparent 1px),
                   linear-gradient(90deg,rgba(255,255,255,.022) 1px,transparent 1px);
  background-size:52px 52px;
  mask-image:radial-gradient(ellipse at 50% 0%,#000 20%,transparent 78%);
}
.app{position:relative; z-index:1; display:grid; grid-template-columns:78px 1fr; height:100vh}

/* ---------- rail ---------- */
.rail{
  display:flex; flex-direction:column; align-items:center; gap:6px; padding:16px 0;
  border-inline-end:1px solid var(--line); background:rgba(9,11,18,.72); backdrop-filter:blur(18px);
}
.brand{
  width:42px; height:42px; border-radius:13px; display:grid; place-items:center;
  background:var(--grad); font-weight:800; font-size:17px; color:#08090f; margin-bottom:18px;
  box-shadow:0 10px 28px -8px rgba(124,92,255,.85); letter-spacing:-.5px;
}
.nav-btn{
  width:46px; height:46px; border-radius:13px; display:grid; place-items:center; cursor:pointer;
  color:var(--fg-mute); border:1px solid transparent; background:transparent; transition:.18s;
  position:relative;
}
.nav-btn:hover{color:var(--fg); background:rgba(255,255,255,.045)}
.nav-btn.active{color:#fff; background:var(--grad-soft); border-color:rgba(124,92,255,.4)}
.nav-btn.active::before{
  content:""; position:absolute; inset-inline-start:-1px; top:14px; bottom:14px; width:2.5px;
  border-radius:2px; background:var(--grad);
}
.nav-btn svg{width:20px;height:20px;stroke:currentColor;fill:none;stroke-width:1.7;
  stroke-linecap:round;stroke-linejoin:round}
.rail .spacer{flex:1}
.rail .ver{font-size:9.5px;color:var(--fg-mute);writing-mode:vertical-rl;letter-spacing:.12em;opacity:.7}

/* ---------- shell ---------- */
.shell{display:flex; flex-direction:column; min-width:0; height:100vh}
.top{
  display:flex; align-items:center; gap:16px; padding:16px 26px; border-bottom:1px solid var(--line);
  background:rgba(8,10,16,.55); backdrop-filter:blur(16px); flex:none;
}
.title h1{font-size:17px;font-weight:700;letter-spacing:-.3px;display:flex;align-items:center;gap:9px}
.title h1 .dot{width:6px;height:6px;border-radius:50%;background:var(--grad);box-shadow:0 0 12px #7c5cff}
.title p{font-size:11.5px;color:var(--fg-mute);margin-top:2px;letter-spacing:.15px}
.top .grow{flex:1}
.pill{
  display:inline-flex;align-items:center;gap:7px;padding:6px 13px;border-radius:999px;font-size:11.5px;
  font-weight:600;border:1px solid var(--line-strong);color:var(--fg-dim);background:rgba(255,255,255,.03);
  letter-spacing:.2px;
}
.pill .led{width:6px;height:6px;border-radius:50%;background:var(--fg-mute)}
.pill.live{color:#a7f3d0;border-color:rgba(52,211,153,.4);background:rgba(52,211,153,.09)}
.pill.live .led{background:var(--green);box-shadow:0 0 0 0 rgba(52,211,153,.7);animation:pulse 1.6s infinite}
@keyframes pulse{70%{box-shadow:0 0 0 7px rgba(52,211,153,0)}100%{box-shadow:0 0 0 0 rgba(52,211,153,0)}}
.btn{
  display:inline-flex;align-items:center;justify-content:center;gap:8px;padding:9px 17px;border-radius:11px;
  font-size:12.5px;font-weight:650;cursor:pointer;border:1px solid var(--line-strong);
  background:rgba(255,255,255,.045);color:var(--fg);transition:.16s;white-space:nowrap;font-family:inherit;
}
.btn:hover{background:rgba(255,255,255,.09);transform:translateY(-1px)}
.btn:active{transform:translateY(0)}
.btn.primary{background:var(--grad);border:none;color:#07080d;box-shadow:0 12px 30px -12px rgba(124,92,255,.95)}
.btn.primary:hover{filter:brightness(1.08)}
.btn.danger{color:#fecaca;border-color:rgba(248,113,113,.35);background:rgba(248,113,113,.1)}
.btn.ghost{background:transparent}
.btn:disabled{opacity:.42;cursor:not-allowed;transform:none;filter:none}
.btn.sm{padding:6px 11px;font-size:11.5px;border-radius:9px}
.btn svg{width:15px;height:15px;stroke:currentColor;fill:none;stroke-width:1.9;stroke-linecap:round;stroke-linejoin:round}

.content{flex:1;overflow-y:auto;overflow-x:hidden;padding:22px 26px 60px;scrollbar-gutter:stable}
.content::-webkit-scrollbar{width:9px;height:9px}
.content::-webkit-scrollbar-thumb{background:rgba(255,255,255,.1);border-radius:9px;border:2px solid transparent;background-clip:content-box}
.content::-webkit-scrollbar-thumb:hover{background:rgba(255,255,255,.2);background-clip:content-box}
.page{display:none;animation:fade .28s ease}
.page.active{display:block}
@keyframes fade{from{opacity:0;transform:translateY(7px)}to{opacity:1;transform:none}}

/* ---------- cards ---------- */
.card{
  background:linear-gradient(170deg,rgba(19,24,38,.85),rgba(12,15,24,.9));
  border:1px solid var(--line); border-radius:var(--r); padding:18px 20px;
  box-shadow:var(--shadow); position:relative; overflow:hidden;
}
.card.hover:hover{border-color:var(--line-strong);transform:translateY(-2px);transition:.2s}
.card-head{display:flex;align-items:center;gap:10px;margin-bottom:15px}
.card-head h2{font-size:12px;font-weight:700;letter-spacing:.13em;text-transform:uppercase;color:var(--fg-dim)}
.card-head .grow{flex:1}
.card-head .hint{font-size:11px;color:var(--fg-mute);font-weight:500;letter-spacing:0}
.grid{display:grid;gap:14px}

/* stats */
.stats{grid-template-columns:repeat(6,1fr);margin-bottom:16px}
.stat{
  background:linear-gradient(170deg,rgba(22,27,42,.9),rgba(11,14,22,.92));
  border:1px solid var(--line);border-radius:14px;padding:14px 15px;position:relative;overflow:hidden;
}
.stat::after{content:"";position:absolute;inset-inline-start:0;top:0;bottom:0;width:3px;background:var(--accent,var(--violet));opacity:.85}
.stat .k{font-size:10px;letter-spacing:.14em;text-transform:uppercase;color:var(--fg-mute);font-weight:650}
.stat .v{font-size:23px;font-weight:750;margin-top:5px;letter-spacing:-.7px;font-variant-numeric:tabular-nums}
.stat .s{font-size:10.5px;color:var(--fg-mute);margin-top:1px}

/* progress */
.bar{height:7px;border-radius:8px;background:rgba(255,255,255,.06);overflow:hidden;position:relative}
.bar > i{display:block;height:100%;width:0;border-radius:8px;background:var(--grad);
  transition:width .45s cubic-bezier(.4,0,.2,1);position:relative;overflow:hidden}
.bar > i::after{content:"";position:absolute;inset:0;background:linear-gradient(90deg,transparent,rgba(255,255,255,.45),transparent);
  animation:shimmer 1.5s infinite}
@keyframes shimmer{0%{transform:translateX(-100%)}100%{transform:translateX(100%)}}
.run-row{display:flex;align-items:center;gap:16px;margin-bottom:12px}
.run-row .txt{font-size:11.5px;color:var(--fg-dim);font-variant-numeric:tabular-nums;min-width:150px}

/* modules */
.mods{display:grid;grid-template-columns:repeat(auto-fill,minmax(178px,1fr));gap:9px}
.mod{
  display:flex;align-items:center;gap:10px;padding:11px 12px;border-radius:12px;cursor:pointer;
  border:1px solid var(--line);background:rgba(255,255,255,.022);transition:.15s;user-select:none;
}
.mod:hover{background:rgba(255,255,255,.05);border-color:var(--line-strong)}
.mod.on{background:var(--grad-soft);border-color:rgba(124,92,255,.45);box-shadow:inset 0 0 0 1px rgba(124,92,255,.12)}
.mod .ico{font-size:15px;width:26px;height:26px;display:grid;place-items:center;border-radius:8px;
  background:rgba(255,255,255,.05);flex:none}
.mod.on .ico{background:rgba(124,92,255,.2)}
.mod .meta{min-width:0;flex:1}
.mod .nm{font-size:12.2px;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.mod .ds{font-size:10.2px;color:var(--fg-mute);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;margin-top:1px}
.mod .ck{width:16px;height:16px;border-radius:5px;border:1.5px solid var(--line-strong);flex:none;
  display:grid;place-items:center;transition:.15s}
.mod.on .ck{background:var(--grad);border-color:transparent}
.mod .ck svg{width:10px;height:10px;stroke:#07080d;stroke-width:3;fill:none;opacity:0;transition:.15s}
.mod.on .ck svg{opacity:1}

/* inputs */
.field{display:flex;flex-direction:column;gap:6px}
.field label{font-size:10.5px;letter-spacing:.1em;text-transform:uppercase;color:var(--fg-mute);font-weight:650}
input[type=text],input[type=number],input[type=password],select,textarea{
  width:100%;padding:10px 13px;border-radius:10px;border:1px solid var(--line-strong);
  background:rgba(6,8,13,.75);color:var(--fg);font-size:13px;font-family:inherit;outline:none;transition:.15s;
}
input:focus,select:focus,textarea:focus{border-color:rgba(124,92,255,.6);box-shadow:0 0 0 3px rgba(124,92,255,.14)}
input::placeholder{color:var(--fg-mute)}
.row{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
.row > .field{flex:1;min-width:140px}

/* dropzone */
.drop{
  border:1.5px dashed rgba(124,92,255,.38);border-radius:14px;padding:26px 20px;text-align:center;
  cursor:pointer;transition:.18s;background:rgba(124,92,255,.045);
}
.drop:hover,.drop.over{background:rgba(124,92,255,.11);border-color:rgba(124,92,255,.75);transform:scale(1.004)}
.drop .big{font-size:30px;margin-bottom:8px;filter:drop-shadow(0 6px 16px rgba(124,92,255,.5))}
.drop h3{font-size:13.5px;font-weight:650;margin-bottom:4px}
.drop p{font-size:11.5px;color:var(--fg-mute);line-height:1.6}
.drop b{color:var(--cyan)}

/* source list */
.src-list{display:flex;flex-direction:column;gap:8px;margin-top:14px;max-height:330px;overflow-y:auto}
.src{
  display:flex;align-items:center;gap:11px;padding:10px 13px;border-radius:11px;
  border:1px solid var(--line);background:rgba(255,255,255,.022);
}
.src .si{font-size:15px;flex:none;width:28px;height:28px;display:grid;place-items:center;
  background:rgba(255,255,255,.05);border-radius:8px}
.src .sn{flex:1;min-width:0}
.src .sn .n{font-size:12.5px;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;direction:ltr;text-align:start}
.src .sn .p{font-size:10.5px;color:var(--fg-mute);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;
  margin-top:1px;direction:ltr;text-align:start;font-family:var(--mono);font-size:10px}
.src .badge{font-size:10.5px;padding:3px 9px;border-radius:999px;background:rgba(52,211,153,.12);
  color:#6ee7b7;font-weight:650;font-variant-numeric:tabular-nums;flex:none}
.src .badge.warn{background:rgba(251,191,36,.12);color:#fcd34d}
.src .x{width:26px;height:26px;border-radius:8px;display:grid;place-items:center;cursor:pointer;
  color:var(--fg-mute);transition:.15s;flex:none;background:transparent;border:none}
.src .x:hover{background:rgba(248,113,113,.15);color:var(--red)}
.src .x svg{width:13px;height:13px;stroke:currentColor;stroke-width:2;fill:none}

/* table */
.tbl-wrap{border:1px solid var(--line);border-radius:13px;overflow:auto;max-height:calc(100vh - 330px);background:rgba(6,8,13,.5)}
table{width:100%;border-collapse:collapse;font-size:12px}
thead th{
  position:sticky;top:0;z-index:2;text-align:start;padding:10px 13px;font-size:10px;letter-spacing:.12em;
  text-transform:uppercase;color:var(--fg-mute);background:#0c0f18;border-bottom:1px solid var(--line);font-weight:700;
  white-space:nowrap;
}
tbody td{padding:9px 13px;border-bottom:1px solid rgba(255,255,255,.035);vertical-align:middle}
tbody tr{transition:.12s}
tbody tr:hover{background:rgba(255,255,255,.028)}
td.mono{font-family:var(--mono);font-size:11px;direction:ltr;text-align:start;max-width:280px;overflow:hidden;
  text-overflow:ellipsis;white-space:nowrap}
td.det{color:var(--fg-dim);max-width:340px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.tag{display:inline-block;padding:2.5px 9px;border-radius:6px;font-size:10px;font-weight:700;letter-spacing:.05em}
.tag.HIT{background:rgba(52,211,153,.15);color:#6ee7b7;box-shadow:0 0 0 1px rgba(52,211,153,.28) inset}
.tag.VALID{background:rgba(34,211,238,.13);color:#67e8f9;box-shadow:0 0 0 1px rgba(34,211,238,.26) inset}
.tag.INVALID{background:rgba(248,113,113,.12);color:#fca5a5;box-shadow:0 0 0 1px rgba(248,113,113,.22) inset}
.tag.ERROR,.tag.BLOCKED{background:rgba(251,191,36,.13);color:#fcd34d;box-shadow:0 0 0 1px rgba(251,191,36,.24) inset}
.tag.EXPIRED,.tag.LOCKED{background:rgba(244,114,182,.13);color:#f9a8d4;box-shadow:0 0 0 1px rgba(244,114,182,.22) inset}
.tag.SKIPPED,.tag.UNKNOWN{background:rgba(255,255,255,.07);color:var(--fg-dim)}
.chips{display:flex;gap:7px;flex-wrap:wrap}
.chip{padding:5px 12px;border-radius:999px;font-size:11px;font-weight:600;cursor:pointer;
  border:1px solid var(--line);color:var(--fg-dim);background:rgba(255,255,255,.022);transition:.15s}
.chip:hover{background:rgba(255,255,255,.07)}
.chip.on{background:var(--grad-soft);border-color:rgba(124,92,255,.5);color:#fff}
.chip .n{opacity:.6;margin-inline-start:5px;font-variant-numeric:tabular-nums}

/* logs */
.logbox{
  font-family:var(--mono);font-size:11.6px;line-height:1.85;background:rgba(4,6,10,.85);
  border:1px solid var(--line);border-radius:13px;padding:14px 16px;height:calc(100vh - 250px);
  overflow-y:auto;direction:ltr;text-align:left;
}
.logbox .l{display:flex;gap:10px;padding:1.5px 0;animation:fade .2s}
.logbox .t{color:#3d4457;flex:none;font-variant-numeric:tabular-nums}
.logbox .m{word-break:break-word;color:#c3cadb}
.logbox .l.ok .m{color:#6ee7b7}
.logbox .l.warn .m{color:#fcd34d}
.logbox .l.error .m{color:#fca5a5}

/* misc */
.empty{text-align:center;padding:46px 20px;color:var(--fg-mute)}
.empty .e{font-size:34px;opacity:.45;margin-bottom:10px}
.empty p{font-size:12px;line-height:1.7}
.sep{height:1px;background:var(--line);margin:16px 0}
.muted{color:var(--fg-mute);font-size:11.5px}
.toast-wrap{position:fixed;bottom:22px;inset-inline-end:22px;display:flex;flex-direction:column;gap:9px;z-index:99}
.toast{
  padding:11px 17px;border-radius:11px;font-size:12.5px;font-weight:600;
  background:rgba(18,23,36,.97);border:1px solid var(--line-strong);box-shadow:var(--shadow);
  animation:slideIn .25s cubic-bezier(.2,1.2,.4,1);max-width:380px;
}
.toast.ok{border-color:rgba(52,211,153,.45);color:#a7f3d0}
.toast.err{border-color:rgba(248,113,113,.45);color:#fecaca}
@keyframes slideIn{from{opacity:0;transform:translateX(24px)}to{opacity:1;transform:none}}
.switch{position:relative;width:40px;height:22px;border-radius:999px;background:rgba(255,255,255,.1);
  cursor:pointer;transition:.2s;flex:none;border:1px solid var(--line)}
.switch::after{content:"";position:absolute;top:2px;inset-inline-start:2px;width:16px;height:16px;border-radius:50%;
  background:#fff;transition:.2s}
.switch.on{background:var(--grad);border-color:transparent}
.switch.on::after{inset-inline-start:20px}
.kv{display:flex;align-items:center;gap:12px;padding:9px 0}
.kv .k{font-size:12px;color:var(--fg-dim);flex:1}
kbd{font-family:var(--mono);font-size:10px;padding:2px 6px;border-radius:5px;background:rgba(255,255,255,.07);
  border:1px solid var(--line-strong);color:var(--fg-dim)}
[dir=rtl] .logbox,[dir=rtl] td.mono,[dir=rtl] .src .sn .p{direction:ltr;text-align:left}
[dir=rtl] .src .sn .n{direction:ltr;text-align:start}
@media (max-width:1180px){.stats{grid-template-columns:repeat(3,1fr)}}
@media (max-width:820px){
  .app{grid-template-columns:60px 1fr}
  .content{padding:16px 14px 50px}
  .top{padding:12px 14px;gap:10px}
  .stats{grid-template-columns:repeat(2,1fr)}
  .title p{display:none}
}
</style>
</head>
<body>
<div class="app">
  <aside class="rail">
    <div class="brand">S</div>
    <button class="nav-btn active" data-page="dash" title="Dashboard">
      <svg viewBox="0 0 24 24"><rect x="3" y="3" width="7" height="9" rx="1.5"/><rect x="14" y="3" width="7" height="5" rx="1.5"/><rect x="14" y="12" width="7" height="9" rx="1.5"/><rect x="3" y="16" width="7" height="5" rx="1.5"/></svg>
    </button>
    <button class="nav-btn" data-page="sources" title="Sources">
      <svg viewBox="0 0 24 24"><path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/></svg>
    </button>
    <button class="nav-btn" data-page="results" title="Results">
      <svg viewBox="0 0 24 24"><path d="M4 6h16M4 12h16M4 18h10"/></svg>
    </button>
    <button class="nav-btn" data-page="logs" title="Logs">
      <svg viewBox="0 0 24 24"><path d="M4 5h16v14H4z"/><path d="M8 9l2.5 2.5L8 14"/><path d="M13 14h4"/></svg>
    </button>
    <button class="nav-btn" data-page="settings" title="Settings">
      <svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="3.2"/><path d="M19.4 15a1.7 1.7 0 0 0 .34 1.87l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.7 1.7 0 0 0-1.87-.34 1.7 1.7 0 0 0-1 1.55V21a2 2 0 1 1-4 0v-.09a1.7 1.7 0 0 0-1.11-1.55 1.7 1.7 0 0 0-1.87.34l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06A1.7 1.7 0 0 0 4.6 15a1.7 1.7 0 0 0-1.55-1H3a2 2 0 1 1 0-4h.09A1.7 1.7 0 0 0 4.6 8.9a1.7 1.7 0 0 0-.34-1.87l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06A1.7 1.7 0 0 0 8.96 4.6h.09a1.7 1.7 0 0 0 1-1.55V3a2 2 0 1 1 4 0v.09a1.7 1.7 0 0 0 1 1.55 1.7 1.7 0 0 0 1.87-.34l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.7 1.7 0 0 0-.34 1.87v.09a1.7 1.7 0 0 0 1.55 1H21a2 2 0 1 1 0 4h-.09a1.7 1.7 0 0 0-1.51 1z"/></svg>
    </button>
    <div class="spacer"></div>
    <button class="nav-btn" id="langBtn" title="Language">ع</button>
    <div class="ver" id="verTag">SYNTEX</div>
  </aside>

  <div class="shell">
    <header class="top">
      <div class="title">
        <h1><span class="dot"></span><span id="appTitle">Syntex Studio</span></h1>
        <p id="appSub">one engine · three frontends · folder &amp; cookie aware</p>
      </div>
      <div class="grow"></div>
      <div class="pill" id="statusPill"><span class="led"></span><span id="statusText">idle</span></div>
      <button class="btn primary" id="runBtn">
        <svg viewBox="0 0 24 24"><path d="M8 5.5v13l11-6.5z" fill="currentColor" stroke="none"/></svg>
        <span id="runLabel">Start</span>
      </button>
      <button class="btn danger" id="stopBtn" disabled>
        <svg viewBox="0 0 24 24"><rect x="7" y="7" width="10" height="10" rx="1.6" fill="currentColor" stroke="none"/></svg>
      </button>
    </header>

    <div class="content">
      <!-- ============ DASHBOARD ============ -->
      <section class="page active" id="page-dash">
        <div class="grid stats" id="stats"></div>

        <div class="card" style="margin-bottom:14px">
          <div class="card-head">
            <h2 data-i18n="progress">Progress</h2><div class="grow"></div>
            <span class="hint" id="etaText">—</span>
          </div>
          <div class="run-row">
            <div class="bar" style="flex:1"><i id="barFill"></i></div>
            <div class="txt" id="barText">0 / 0</div>
          </div>
          <div class="row" style="margin-top:14px">
            <div class="field" style="max-width:150px">
              <label data-i18n="threads">Threads</label>
              <input type="number" id="threadsInput" min="1" max="500" value="25">
            </div>
            <div class="field" style="max-width:280px">
              <label data-i18n="proxyfile">Proxy list (optional)</label>
              <input type="text" id="proxyInput" placeholder="proxies.txt" dir="ltr">
            </div>
            <div style="display:flex;align-items:center;gap:9px;margin-top:16px">
              <div class="switch" id="proxySwitch"></div>
              <span class="muted" data-i18n="useproxy">Use proxies</span>
            </div>
            <div style="display:flex;align-items:center;gap:9px;margin-top:16px">
              <div class="switch on" id="resumeSwitch"></div>
              <span class="muted" data-i18n="resume">Resume</span>
            </div>
          </div>
        </div>

        <div class="card">
          <div class="card-head">
            <h2 data-i18n="modules">Checkers</h2><div class="grow"></div>
            <button class="btn sm ghost" id="allBtn" data-i18n="toggleall">All / none</button>
          </div>
          <div class="mods" id="mods"></div>
        </div>
      </section>

      <!-- ============ SOURCES ============ -->
      <section class="page" id="page-sources">
        <div class="card" style="margin-bottom:14px">
          <div class="card-head">
            <h2 data-i18n="inputs">Input sources</h2><div class="grow"></div>
            <span class="hint" id="srcSummary">0 combos</span>
          </div>

          <div class="drop" id="drop">
            <div class="big">📂</div>
            <h3 data-i18n="droptitle">Drop combo files or whole folders here</h3>
            <p data-i18n="dropdesc">.txt · .json · .csv · .zip — folders are scanned recursively,<br>duplicates are removed automatically</p>
          </div>
          <input type="file" id="fileInput" multiple style="display:none">
          <input type="file" id="dirInput" webkitdirectory directory multiple style="display:none">

          <div class="row" style="margin-top:14px">
            <button class="btn" id="pickFiles">＋ <span data-i18n="addfiles">Add files</span></button>
            <button class="btn" id="pickFolder">🗂 <span data-i18n="addfolder">Add folder</span></button>
            <div class="field" style="flex:1;min-width:220px">
              <input type="text" id="pathInput" placeholder="/home/user/combos  ·  C:\\combos" dir="ltr">
            </div>
            <button class="btn ghost" id="scanPath" data-i18n="scan">Scan path</button>
            <button class="btn ghost" id="clearSrc" data-i18n="clearall">Clear all</button>
          </div>

          <div class="src-list" id="srcList"></div>
        </div>

        <div class="card">
          <div class="card-head"><h2 data-i18n="breakdown">Breakdown</h2></div>
          <div class="grid" style="grid-template-columns:repeat(4,1fr)" id="breakdown"></div>
        </div>
      </section>

      <!-- ============ RESULTS ============ -->
      <section class="page" id="page-results">
        <div class="card" style="margin-bottom:14px;padding:14px 18px">
          <div class="row">
            <div class="chips" id="filters"></div>
            <div class="grow" style="flex:1"></div>
            <input type="text" id="searchInput" placeholder="Search email / detail…" style="max-width:250px" dir="ltr">
            <button class="btn sm" id="copyBtn" data-i18n="copyhits">Copy hits</button>
            <a class="btn sm" href="/api/export?kind=hits" id="exportBtn" data-i18n="exporthits">Export</a>
          </div>
        </div>
        <div class="tbl-wrap">
          <table>
            <thead><tr>
              <th style="width:44px">#</th>
              <th data-i18n="colaccount">Account</th>
              <th data-i18n="colmodule">Module</th>
              <th data-i18n="colstatus">Status</th>
              <th data-i18n="coldetail">Detail</th>
              <th style="width:70px" data-i18n="coltime">Time</th>
            </tr></thead>
            <tbody id="resBody"></tbody>
          </table>
          <div class="empty" id="resEmpty"><div class="e">📊</div><p data-i18n="noresults">No results yet — add inputs and press Start.</p></div>
        </div>
      </section>

      <!-- ============ LOGS ============ -->
      <section class="page" id="page-logs">
        <div class="card" style="padding:14px 18px;margin-bottom:14px">
          <div class="row">
            <h2 style="font-size:12px;letter-spacing:.13em;text-transform:uppercase;color:var(--fg-dim)" data-i18n="console">Console</h2>
            <div class="grow" style="flex:1"></div>
            <button class="btn sm ghost" id="clearLog" data-i18n="clearlog">Clear</button>
          </div>
        </div>
        <div class="logbox" id="logBox"></div>
      </section>

      <!-- ============ SETTINGS ============ -->
      <section class="page" id="page-settings">
        <div class="card" style="margin-bottom:14px">
          <div class="card-head"><h2 data-i18n="engine">Engine</h2></div>
          <div class="grid" style="grid-template-columns:repeat(auto-fit,minmax(160px,1fr))">
            <div class="field"><label data-i18n="threads">Threads</label><input type="number" id="sThreads" min="1" max="500"></div>
            <div class="field"><label data-i18n="timeout">Timeout (s)</label><input type="number" id="sTimeout" min="5" max="180"></div>
            <div class="field"><label data-i18n="retries">Retries</label><input type="number" id="sRetries" min="0" max="10"></div>
            <div class="field"><label data-i18n="delaymin">Delay min (s)</label><input type="number" id="sDelayMin" step="0.05" min="0"></div>
            <div class="field"><label data-i18n="delaymax">Delay max (s)</label><input type="number" id="sDelayMax" step="0.05" min="0"></div>
            <div class="field"><label data-i18n="outdir">Results folder</label><input type="text" id="sOutDir" dir="ltr"></div>
          </div>
        </div>
        <div class="card" style="margin-bottom:14px">
          <div class="card-head"><h2 data-i18n="notify">Notifications</h2></div>
          <div class="grid" style="grid-template-columns:1fr 1fr">
            <div class="field"><label>Discord webhook</label><input type="text" id="sWebhook" placeholder="https://discord.com/api/webhooks/…" dir="ltr"></div>
            <div class="field"><label>Telegram token</label><input type="password" id="sTgToken" placeholder="123456:ABC…" dir="ltr"></div>
            <div class="field"><label>Telegram chat id</label><input type="text" id="sTgChat" placeholder="-100…" dir="ltr"></div>
          </div>
        </div>
        <div class="row">
          <button class="btn primary" id="saveSettings" data-i18n="save">Save settings</button>
          <span class="muted" id="saveHint"></span>
        </div>
      </section>
    </div>
  </div>
</div>
<div class="toast-wrap" id="toasts"></div>

<script>
"use strict";
const TOKEN = new URLSearchParams(location.search).get("t") || "";
const api = (path, body) => fetch(path + (path.includes("?") ? "&" : "?") + "t=" + encodeURIComponent(TOKEN), {
  method: body === undefined ? "GET" : "POST",
  headers: {"Content-Type": "application/json", "X-Token": TOKEN},
  body: body === undefined ? undefined : JSON.stringify(body),
}).then(r => r.json());

/* ---------- i18n ---------- */
const I18N = {
  en: {
    progress:"Progress", threads:"Threads", proxyfile:"Proxy list (optional)", useproxy:"Use proxies",
    resume:"Resume", modules:"Checkers", toggleall:"All / none", inputs:"Input sources",
    droptitle:"Drop combo files or whole folders here",
    dropdesc:".txt · .json · .csv · .zip — folders are scanned recursively,<br>duplicates are removed automatically",
    addfiles:"Add files", addfolder:"Add folder", scan:"Scan path", clearall:"Clear all",
    breakdown:"Breakdown", copyhits:"Copy hits", exporthits:"Export", colaccount:"Account",
    colmodule:"Module", colstatus:"Status", coldetail:"Detail", coltime:"Time",
    noresults:"No results yet — add inputs and press Start.", console:"Console", clearlog:"Clear",
    engine:"Engine", timeout:"Timeout (s)", retries:"Retries", delaymin:"Delay min (s)",
    delaymax:"Delay max (s)", outdir:"Results folder", notify:"Notifications", save:"Save settings",
    idle:"idle", running:"running", done:"done", start:"Start", stop:"Stopping…",
    total:"Total", valid:"Valid", hits:"Hits", errors:"Errors", cpm:"CPM", eta:"ETA",
    of:"of", sources:"sources", nosource:"No inputs yet — drop a folder above.", saved:"Settings saved",
    removed:"Source removed", cleared:"Cleared", copied:"Hits copied", nothing:"Nothing to copy yet",
    jobs:"jobs", folder:"Folder", file:"File", upload:"Upload", archive:"Archive", lines:"lines",
  },
  ar: {
    progress:"التقدّم", threads:"الخيوط", proxyfile:"ملف البروكسي (اختياري)", useproxy:"استخدام بروكسي",
    resume:"استكمال", modules:"الفحوصات", toggleall:"الكل / لا شيء", inputs:"مصادر الإدخال",
    droptitle:"اسحب ملفات الكومبو أو المجلدات هنا",
    dropdesc:".txt · .json · .csv · .zip — يتم فحص المجلدات بشكل متداخل،<br>ويُحذف المكرر تلقائياً",
    addfiles:"إضافة ملفات", addfolder:"إضافة مجلد", scan:"فحص المسار", clearall:"حذف الكل",
    breakdown:"التفصيل", copyhits:"نسخ النتائج", exporthits:"تصدير", colaccount:"الحساب",
    colmodule:"الموديول", colstatus:"الحالة", coldetail:"التفاصيل", coltime:"الوقت",
    noresults:"لا توجد نتائج بعد — أضف مدخلات واضغط بدء.", console:"السجل", clearlog:"تفريغ",
    engine:"المحرّك", timeout:"المهلة (ث)", retries:"إعادة المحاولة", delaymin:"أقل تأخير (ث)",
    delaymax:"أقصى تأخير (ث)", outdir:"مجلد النتائج", notify:"الإشعارات", save:"حفظ الإعدادات",
    idle:"خامل", running:"يعمل", done:"انتهى", start:"بدء", stop:"جارٍ الإيقاف…",
    total:"الإجمالي", valid:"صالح", hits:"إصابات", errors:"أخطاء", cpm:"سرعة/دقيقة", eta:"الوقت المتبقي",
    of:"من", sources:"مصادر", nosource:"لا مدخلات بعد — اسحب مجلداً بالأعلى.", saved:"تم حفظ الإعدادات",
    removed:"تم حذف المصدر", cleared:"تم الحذف", copied:"تم نسخ النتائج", nothing:"لا يوجد ما يُنسخ",
    jobs:"مهمة", folder:"مجلد", file:"ملف", upload:"مرفوع", archive:"أرشيف", lines:"سطر",
  },
};
let lang = localStorage.getItem("syntex.lang") || "en";
const t = key => (I18N[lang] && I18N[lang][key]) || I18N.en[key] || key;
function applyLang() {
  document.documentElement.lang = lang;
  document.documentElement.dir = lang === "ar" ? "rtl" : "ltr";
  document.querySelectorAll("[data-i18n]").forEach(el => {
    const key = el.dataset.i18n;
    if (el.tagName === "INPUT") el.placeholder = t(key);
    else if (el.dataset.html === "1") el.innerHTML = t(key);
    else el.textContent = t(key);
  });
  document.querySelector('[data-i18n="dropdesc"]').dataset.html = "1";
  renderStats(); renderSources(); renderResults(); setStatus(state.running);
}

/* ---------- state ---------- */
const state = {
  running:false, stats:{}, results:[], logs:[], modules:[], sources:{items:[],summary:{}},
  settings:{}, filter:"ALL", search:"", selected:new Set(["account","minecraft"]),
  proxyOn:false, resumeOn:true,
};

/* ---------- helpers ---------- */
const $ = s => document.querySelector(s);
const el = (tag, cls, html) => { const n = document.createElement(tag); if (cls) n.className = cls;
  if (html !== undefined) n.innerHTML = html; return n; };
const esc = s => String(s == null ? "" : s).replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
function toast(msg, kind) {
  const node = el("div", "toast " + (kind || ""), esc(msg));
  $("#toasts").appendChild(node);
  setTimeout(() => { node.style.opacity = "0"; node.style.transform = "translateX(20px)";
    node.style.transition = ".3s"; setTimeout(() => node.remove(), 320); }, 2600);
}
function fmtNum(n) { return Number(n || 0).toLocaleString(); }
function fmtTime(sec) {
  sec = Math.max(0, Math.round(sec || 0));
  if (sec < 60) return sec + "s";
  const m = Math.floor(sec / 60), s = sec % 60;
  if (m < 60) return m + "m " + String(s).padStart(2, "0") + "s";
  return Math.floor(m / 60) + "h " + String(m % 60).padStart(2, "0") + "m";
}

/* ---------- nav ---------- */
document.querySelectorAll(".nav-btn[data-page]").forEach(btn => {
  btn.onclick = () => {
    document.querySelectorAll(".nav-btn[data-page]").forEach(b => b.classList.toggle("active", b === btn));
    document.querySelectorAll(".page").forEach(p => p.classList.toggle("active", p.id === "page-" + btn.dataset.page));
    if (btn.dataset.page === "results") renderResults();
    if (btn.dataset.page === "logs") { const box = $("#logBox"); box.scrollTop = box.scrollHeight; }
  };
});
$("#langBtn").onclick = () => { lang = lang === "en" ? "ar" : "en"; localStorage.setItem("syntex.lang", lang); applyLang(); };

/* ---------- stats ---------- */
function renderStats() {
  const s = state.stats || {};
  const items = [
    ["total", s.total, "—", "var(--violet)"],
    ["done", s.done, (s.total ? Math.round((s.done / s.total) * 100) + "%" : "—"), "var(--cyan)"],
    ["valid", s.valid, t("valid"), "var(--green)"],
    ["hits", s.hits, "★", "var(--amber)"],
    ["errors", s.errors, "!", "var(--red)"],
    ["cpm", Math.round(s.cpm || 0), "eta " + fmtTime(s.eta), "var(--pink)"],
  ];
  const box = $("#stats");
  if (box.dataset.sig === JSON.stringify(items)) return;
  box.dataset.sig = JSON.stringify(items);
  box.innerHTML = items.map(([k, v, sub, color]) => `
    <div class="stat" style="--accent:${color}">
      <div class="k">${esc(t(k) || k)}</div>
      <div class="v">${esc(fmtNum(v))}</div>
      <div class="s">${esc(sub)}</div>
    </div>`).join("");
  const pct = s.total ? Math.min(100, (s.done / s.total) * 100) : 0;
  $("#barFill").style.width = pct + "%";
  $("#barText").textContent = `${fmtNum(s.done)} ${t("of")} ${fmtNum(s.total)} · ${pct.toFixed(1)}%`;
  $("#etaText").textContent = s.done ? `${t("eta")} ${fmtTime(s.eta)} · ${Math.round(s.cpm || 0)} ${t("cpm")}` : "—";
}

function setStatus(running) {
  state.running = !!running;
  const pill = $("#statusPill");
  pill.classList.toggle("live", state.running);
  $("#statusText").textContent = state.running ? t("running") : (state.stats.done ? t("done") : t("idle"));
  $("#runBtn").disabled = state.running;
  $("#stopBtn").disabled = !state.running;
  $("#runLabel").textContent = state.running ? t("running") : t("start");
}

/* ---------- modules ---------- */
function renderModules() {
  const box = $("#mods");
  box.innerHTML = state.modules.map(m => `
    <div class="mod ${state.selected.has(m.name) ? "on" : ""}" data-mod="${esc(m.name)}">
      <div class="ico">${esc(m.icon || "•")}</div>
      <div class="meta"><div class="nm">${esc(m.label)}</div><div class="ds">${esc(m.name)}</div></div>
      <div class="ck"><svg viewBox="0 0 24 24"><path d="M4 12l5 5L20 6"/></svg></div>
    </div>`).join("");
  box.querySelectorAll(".mod").forEach(node => {
    node.onclick = () => {
      const name = node.dataset.mod;
      if (state.selected.has(name)) state.selected.delete(name); else state.selected.add(name);
      node.classList.toggle("on", state.selected.has(name));
    };
  });
}
$("#allBtn").onclick = () => {
  const all = state.selected.size === state.modules.length;
  state.selected = new Set(all ? [] : state.modules.map(m => m.name));
  renderModules();
};

/* ---------- sources ---------- */
function renderSources() {
  const data = state.sources || {items: [], summary: {}};
  const sum = data.summary || {};
  $("#srcSummary").textContent = `${fmtNum(sum.total || 0)} ${t("lines")} · ${data.items.length} ${t("sources")}`;
  const list = $("#srcList");
  if (!data.items.length) {
    list.innerHTML = `<div class="empty"><div class="e">📭</div><p>${esc(t("nosource"))}</p></div>`;
  } else {
    list.innerHTML = data.items.map(item => {
      const icon = item.kind === "folder" ? "🗂" : item.kind === "archive" ? "🗜" : item.kind === "upload" ? "☁️" : "📄";
      const badge = item.error ? `<span class="badge warn">${esc(item.error)}</span>`
        : `<span class="badge">${fmtNum(item.count)}</span>`;
      const sub = [item.files ? item.files + " files" : "", item.cookies ? item.cookies + " cookies" : "",
                   item.codes ? item.codes + " codes" : ""].filter(Boolean).join(" · ");
      return `<div class="src">
        <div class="si">${icon}</div>
        <div class="sn"><div class="n">${esc(item.name)}</div>
          <div class="p">${esc(item.path || sub || item.kind)}</div></div>
        ${badge}
        <button class="x" data-remove="${esc(item.id)}" title="remove">
          <svg viewBox="0 0 24 24"><path d="M6 6l12 12M18 6L6 18"/></svg></button>
      </div>`;
    }).join("");
    list.querySelectorAll("[data-remove]").forEach(btn => {
      btn.onclick = async () => {
        const res = await api("/api/remove-source", {id: btn.dataset.remove});
        if (res.sources) { state.sources = res.sources; renderSources(); toast(t("removed"), "ok"); }
      };
    });
  }
  const bd = $("#breakdown");
  const rows = [["total", sum.total, "var(--violet)"], ["combos", sum.combos, "var(--cyan)"],
                ["cookies", sum.cookies, "var(--green)"], ["codes", sum.codes, "var(--amber)"]];
  bd.innerHTML = rows.map(([k, v, c]) => `
    <div class="stat" style="--accent:${c}"><div class="k">${esc(k)}</div>
      <div class="v">${esc(fmtNum(v))}</div></div>`).join("");
}

async function addPaths(paths) {
  const res = await api("/api/add-paths", {paths});
  if (!res.ok) { toast(res.error || "failed", "err"); return; }
  state.sources = res.sources; renderSources();
  toast(`+${res.added} ${t("lines")}` + (res.errors && res.errors.length ? " · " + res.errors[0] : ""), "ok");
}
$("#scanPath").onclick = () => {
  const value = $("#pathInput").value.trim();
  if (!value) { toast("paste a path first", "err"); return; }
  addPaths([value]);
};
$("#pathInput").addEventListener("keydown", e => { if (e.key === "Enter") $("#scanPath").click(); });
$("#clearSrc").onclick = async () => {
  const res = await api("/api/clear-sources", {});
  if (res.sources) { state.sources = res.sources; renderSources(); toast(t("cleared"), "ok"); }
};
$("#pickFiles").onclick = () => $("#fileInput").click();
$("#pickFolder").onclick = () => $("#dirInput").click();
$("#fileInput").onchange = e => uploadFiles(e.target.files);
$("#dirInput").onchange = e => uploadFiles(e.target.files);

function readFile(file) {
  return new Promise(resolve => {
    const reader = new FileReader();
    reader.onload = () => {
      const bytes = new Uint8Array(reader.result);
      let binary = "";
      const chunk = 0x8000;
      for (let i = 0; i < bytes.length; i += chunk) {
        binary += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
      }
      resolve({name: file.name, path: file.webkitRelativePath || file.name, b64: btoa(binary)});
    };
    reader.readAsArrayBuffer(file);
  });
}

async function uploadFiles(fileList) {
  const files = Array.from(fileList || []);
  if (!files.length) return;
  const TEXT = /\.(txt|lst|list|combo|combos|csv|log|dat|json|jsonl|ndjson|ini|conf|cfg|text|me|zip)$/i;
  const picked = files.filter(f => TEXT.test(f.name) || f.type === "application/zip").slice(0, 3000);
  if (!picked.length) { toast("no .txt / .json / .zip in that selection", "err"); return; }
  toast(`reading ${picked.length} file(s)…`);
  const payload = [];
  for (const file of picked) payload.push(await readFile(file));
  const res = await api("/api/upload", {files: payload});
  if (!res.ok) { toast(res.error || "upload failed", "err"); return; }
  state.sources = res.sources; renderSources();
  toast(`+${res.added} ${t("lines")}` + (res.duplicates ? ` · ${res.duplicates} dupes` : ""), "ok");
}

/* dropzone */
const drop = $("#drop");
drop.onclick = () => $("#fileInput").click();
["dragenter", "dragover"].forEach(ev => drop.addEventListener(ev, e => {
  e.preventDefault(); drop.classList.add("over");
}));
["dragleave", "drop"].forEach(ev => drop.addEventListener(ev, e => {
  e.preventDefault(); drop.classList.remove("over");
}));
drop.addEventListener("drop", async e => {
  const items = e.dataTransfer.items;
  if (!items) return;
  const files = [];
  const walk = async entry => {
    if (!entry) return;
    if (entry.isFile) {
      const file = await new Promise(res => entry.file(res));
      files.push(file);
    } else if (entry.isDirectory) {
      const reader = entry.createReader();
      const entries = await new Promise(res => reader.readEntries(res));
      for (const child of entries) await walk(child);
    }
  };
  for (const item of items) {
    const entry = item.webkitGetAsEntry && item.webkitGetAsEntry();
    if (entry) await walk(entry);
  }
  if (files.length) uploadFiles(files);
});

/* ---------- results ---------- */
function statusCounts() {
  const counts = {ALL: state.results.length};
  state.results.forEach(r => { counts[r.status] = (counts[r.status] || 0) + 1; });
  return counts;
}
function renderFilters() {
  const counts = statusCounts();
  const order = ["ALL", "HIT", "VALID", "INVALID", "ERROR", "BLOCKED", "EXPIRED", "SKIPPED"];
  const box = $("#filters");
  box.innerHTML = order.filter(s => s === "ALL" || counts[s]).map(s => `
    <button class="chip ${state.filter === s ? "on" : ""}" data-filter="${s}">
      ${esc(s)}<span class="n">${fmtNum(counts[s] || 0)}</span></button>`).join("");
  box.querySelectorAll(".chip").forEach(c => c.onclick = () => { state.filter = c.dataset.filter; renderResults(); });
}
function renderResults() {
  renderFilters();
  const search = state.search.toLowerCase();
  const rows = state.results.filter(r =>
    (state.filter === "ALL" || r.status === state.filter) &&
    (!search || (r.email + r.detail + r.module).toLowerCase().includes(search))
  ).slice(0, 600);
  const body = $("#resBody");
  $("#resEmpty").style.display = state.results.length ? "none" : "block";
  body.innerHTML = rows.map((r, i) => `<tr>
      <td class="mono" style="color:var(--fg-mute)">${i + 1}</td>
      <td class="mono">${esc(r.email || r.combo)}</td>
      <td style="color:var(--fg-dim)">${esc(r.module)}</td>
      <td><span class="tag ${esc(r.status)}">${esc(r.status)}</span></td>
      <td class="det" title="${esc(r.detail)}">${esc(r.detail)}</td>
      <td class="mono" style="color:var(--fg-mute)">${Number(r.duration || 0).toFixed(1)}s</td>
    </tr>`).join("");
}
$("#searchInput").oninput = e => { state.search = e.target.value; renderResults(); };
$("#copyBtn").onclick = async () => {
  const lines = state.results.filter(r => r.status === "HIT" || r.status === "VALID")
    .map(r => `${r.combo || r.email} | ${r.module} | ${r.status} | ${r.detail}`).join("\n");
  if (!lines) { toast(t("nothing"), "err"); return; }
  try { await navigator.clipboard.writeText(lines); toast(t("copied"), "ok"); }
  catch (_) { toast("clipboard blocked by the browser", "err"); }
};
$("#exportBtn").onclick = e => {
  e.preventDefault();
  window.location = `/api/export?kind=hits&t=${encodeURIComponent(TOKEN)}`;
};

/* ---------- logs ---------- */
function renderLog() {
  const box = $("#logBox");
  const near = box.scrollHeight - box.scrollTop - box.clientHeight < 120;
  box.innerHTML = state.logs.slice(-500).map(l => `
    <div class="l ${esc(l.l || "info")}"><span class="t">${esc(l.t)}</span>
    <span class="m">${esc(l.m)}</span></div>`).join("");
  if (near) box.scrollTop = box.scrollHeight;
}
$("#clearLog").onclick = () => { state.logs = []; renderLog(); };

/* ---------- settings ---------- */
function fillSettings() {
  const s = state.settings || {};
  $("#sThreads").value = s.threads || 25;
  $("#sTimeout").value = s.timeout || 25;
  $("#sRetries").value = s.retries ?? 3;
  $("#sDelayMin").value = s.delay_min ?? 0.15;
  $("#sDelayMax").value = s.delay_max ?? 0.6;
  $("#sOutDir").value = s.output_dir || "results";
  $("#sWebhook").value = s.webhook || "";
  $("#sTgToken").value = s.telegram_token || "";
  $("#sTgChat").value = s.telegram_chat || "";
  $("#threadsInput").value = s.threads || 25;
  $("#proxyInput").value = s.proxy_file || "";
  state.proxyOn = !!s.proxy_enabled;
  state.resumeOn = s.resume !== false;
  $("#proxySwitch").classList.toggle("on", state.proxyOn);
  $("#resumeSwitch").classList.toggle("on", state.resumeOn);
}
$("#saveSettings").onclick = async () => {
  const payload = {
    threads: +$("#sThreads").value, timeout: +$("#sTimeout").value,
    retries: +$("#sRetries").value, delay_min: +$("#sDelayMin").value,
    delay_max: +$("#sDelayMax").value, output_dir: $("#sOutDir").value,
    webhook: $("#sWebhook").value, telegram_token: $("#sTgToken").value,
    telegram_chat: $("#sTgChat").value, resume: state.resumeOn,
  };
  const res = await api("/api/settings", payload);
  if (res.ok) { state.settings = res.settings; fillSettings(); toast(t("saved"), "ok"); }
};
$("#proxySwitch").onclick = e => {
  state.proxyOn = !state.proxyOn; e.currentTarget.classList.toggle("on", state.proxyOn);
};
$("#resumeSwitch").onclick = e => {
  state.resumeOn = !state.resumeOn; e.currentTarget.classList.toggle("on", state.resumeOn);
};

/* ---------- run ---------- */
$("#runBtn").onclick = async () => {
  if (!state.sources.items.length) {
    document.querySelector('[data-page="sources"]').click();
    toast(t("nosource"), "err");
    return;
  }
  const modules = Array.from(state.selected);
  if (!modules.length) { toast("pick at least one checker", "err"); return; }
  state.results = []; renderResults();
  const res = await api("/api/run", {
    modules, threads: +$("#threadsInput").value || 25,
    proxy_file: $("#proxyInput").value.trim(), proxy_enabled: state.proxyOn,
  });
  if (!res.ok) { toast(res.error || "failed", "err"); return; }
  setStatus(true);
};
$("#stopBtn").onclick = () => api("/api/stop", {}).then(() => toast(t("stop")));
document.addEventListener("keydown", e => {
  if ((e.ctrlKey || e.metaKey) && e.key === "Enter") { e.preventDefault(); $("#runBtn").click(); }
});

/* ---------- live stream ---------- */
function connect() {
  const es = new EventSource("/api/events?t=" + encodeURIComponent(TOKEN));
  es.onmessage = ev => {
    let data; try { data = JSON.parse(ev.data); } catch (_) { return; }
    if (data.type === "progress") { state.stats = data.payload; renderStats(); }
    else if (data.type === "result") {
      state.results.unshift(data.payload);
      if (state.results.length > 4000) state.results.length = 4000;
      if (document.getElementById("page-results").classList.contains("active")) renderResults();
      else { const c = statusCounts(); }
    }
    else if (data.type === "log") { state.logs.push(data.payload); renderLog(); }
    else if (data.type === "started") { state.stats = Object.assign({}, state.stats, {total: data.payload.total}); setStatus(true); renderStats(); }
    else if (data.type === "finished") { state.stats = data.payload; setStatus(false); renderStats(); renderResults(); }
    else if (data.type === "sources") { state.sources = data.payload; renderSources(); }
  };
  es.onerror = () => { es.close(); setTimeout(connect, 1800); };
}

/* ---------- boot ---------- */
(async function boot() {
  applyLang();
  const res = await api("/api/state");
  if (!res.ok) { toast("cannot reach the engine", "err"); return; }
  const s = res.state;
  state.stats = s.stats; state.results = s.results; state.logs = s.logs;
  state.modules = s.modules; state.sources = s.sources; state.settings = s.settings;
  document.getElementById("verTag").textContent = "v" + s.app.version;
  document.getElementById("appSub").textContent =
    `${s.app.name} v${s.app.version} · one engine · three frontends`;
  const picked = s.modules.filter(m => ["account", "minecraft"].includes(m.name)).map(m => m.name);
  state.selected = new Set(picked || s.modules.slice(0, 2).map(m => m.name));
  renderModules(); renderStats(); renderSources(); renderResults(); renderLog(); fillSettings();
  setStatus(s.running);
  if (!location.search.includes("nostream")) connect();
})();
</script>
</body>
</html>
"""
