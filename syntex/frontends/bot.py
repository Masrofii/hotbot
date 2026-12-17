"""Telegram bot frontend — talks to the Bot API directly (no heavy SDK).

Commands
  /start  /help            usage
  /modules                 module table
  /run <module> [threads]  then send a .txt file with one combo per line
  /check <module> <combo>  single check
  /status                  progress of the running job
  /stop                    cancel the running job
  /hits                    send the hits file

Every answer comes from the same :class:`Engine` the CLI and GUI use, so a bot
run and a GUI run produce identical result lines.
"""
from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Dict, List, Optional

from ..config import Config, data_dir
from ..core import GLOBAL_BUS, EventType, HTTPClient
from ..models import Combo, Progress, Result, Status
from ..services import resolve, table
from ..version import APP_NAME, __version__

API = "https://api.telegram.org/bot{token}/{method}"
HELP = (
    f"<b>{APP_NAME} {__version__}</b>\n\n"
    "/modules — list checkers\n"
    "/run &lt;module|all&gt; — then send a .txt file (one combo per line)\n"
    "/check &lt;module&gt; &lt;combo&gt; — single check\n"
    "/status — current job\n"
    "/stop — cancel\n"
    "/hits — download hits file\n\n"
    "Modules: account, balance, orders, xboxcodes, rewards, minecraft, xbox, "
    "ban, inbox, nitro, redeem, gift"
)


class SyntexBot:
    def __init__(self, config: Optional[Config] = None) -> None:
        self.config = config or Config.load()
        self.token = (self.config.bot.token or "").strip()
        if not self.token:
            raise SystemExit("bot.token is empty — set it in config.json or BOT_TOKEN")
        self.owner = int(self.config.bot.owner_id or 0)
        self.allowed = [int(x) for x in (self.config.bot.allowed_users or [])]
        self.offset = 0
        self.pending: Dict[int, List[str]] = {}
        self.engine = None
        self.worker: Optional[threading.Thread] = None
        self.stats: Dict[str, float] = {}
        self.chat_for_progress = 0

    # -- api -------------------------------------------------------------- #
    def api(self, method: str, **params) -> Dict:
        url = API.format(token=self.token, method=method)
        with HTTPClient(None, timeout=30, retries=1) as client:
            response = client.post(url, json=params)
        return response.json({}) or {}

    def send(self, chat_id: int, text: str) -> None:
        self.api("sendMessage", chat_id=chat_id, text=text[:4000],
                 parse_mode="HTML", disable_web_page_preview=True)

    def send_file(self, chat_id: int, path: str, caption: str = "") -> bool:
        target = Path(path)
        if not target.exists() or target.stat().st_size == 0:
            self.send(chat_id, "file not found")
            return False
        url = API.format(token=self.token, method="sendDocument")
        try:
            with HTTPClient(None, timeout=120, retries=1) as client:
                response = client.post(
                    url,
                    data={"chat_id": chat_id, "caption": caption[:200],
                          "parse_mode": "HTML"},
                    files={"document": (target.name, target.read_bytes())},
                )
            return bool((response.json({}) or {}).get("ok"))
        except Exception:
            return False

    def _download(self, file_id: str) -> Optional[str]:
        info = self.api("getFile", file_id=file_id)
        result = info.get("result") or {}
        remote = result.get("file_path")
        if not remote:
            return None
        url = f"https://api.telegram.org/file/bot{self.token}/{remote}"
        target = data_dir() / f"upload-{int(time.time())}.txt"
        try:
            with HTTPClient(None, timeout=120, retries=1) as client:
                response = client.get(url)
            target.write_bytes(response.text.encode("utf-8", "ignore"))
            return str(target)
        except Exception:
            return None

    # -- access ----------------------------------------------------------- #
    def allowed_user(self, user_id: int) -> bool:
        if not self.allowed and not self.owner:
            return True
        return user_id == self.owner or user_id in self.allowed

    # -- handlers --------------------------------------------------------- #
    def handle(self, update: Dict) -> None:
        message = update.get("message") or update.get("edited_message") or {}
        chat_id = (message.get("chat") or {}).get("id")
        user_id = (message.get("from") or {}).get("id", 0)
        if not chat_id:
            return
        if not self.allowed_user(user_id):
            self.send(chat_id, "not allowed — ask the owner for access")
            return

        text = (message.get("text") or "").strip()
        document = message.get("document")

        if document:
            self.on_document(chat_id, document)
            return
        if not text:
            return

        lower = text.lower()
        if lower.startswith("/start") or lower.startswith("/help"):
            self.send(chat_id, HELP)
        elif lower.startswith("/modules"):
            self.send(chat_id, "<pre>" + table() + "</pre>")
        elif lower.startswith("/run"):
            parts = text.split()
            if len(parts) < 2:
                self.send(chat_id, "usage: /run &lt;module|all&gt; [threads]")
                return
            threads = parts[2] if len(parts) > 2 and parts[2].isdigit() else None
            self.pending[chat_id] = [parts[1]] + ([threads] if threads else [])
            self.send(chat_id, f"send a .txt file of combos for <b>{parts[1]}</b> now")
        elif lower.startswith("/check"):
            parts = text.split(maxsplit=2)
            if len(parts) < 3:
                self.send(chat_id, "usage: /check &lt;module&gt; &lt;combo&gt;")
                return
            self.on_single(chat_id, parts[1], parts[2])
        elif lower.startswith("/status"):
            self.send(chat_id, self.status_text())
        elif lower.startswith("/stop"):
            if self.engine:
                self.engine.cancel()
                self.send(chat_id, "stopping…")
            else:
                self.send(chat_id, "nothing running")
        elif lower.startswith("/hits"):
            hits = Path(self.config.general.output_dir) / (self.config.general.hits_file or "hits.txt")
            self.send_file(chat_id, str(hits), "hits")
        else:
            self.send(chat_id, "unknown command — /help")

    def on_single(self, chat_id: int, name: str, combo_text: str) -> None:
        modules = resolve([name])
        if not modules:
            self.send(chat_id, f"no such module: {name}")
            return
        from ..engine import Engine

        engine = Engine(self.config)
        result: Result = engine.run_one(modules[0], Combo.parse(combo_text))
        self.send(chat_id, f"<code>{result.line()[:1500]}</code>")

    def on_document(self, chat_id: int, document: Dict) -> None:
        pending = self.pending.pop(chat_id, None)
        if not pending:
            self.send(chat_id, "use /run &lt;module&gt; first, then send the file")
            return
        size = int(document.get("file_size") or 0)
        limit = int(self.config.bot.max_file_mb or 50) * 1024 * 1024
        if size > limit:
            self.send(chat_id, f"file too big (limit {self.config.bot.max_file_mb} MB)")
            return
        path = self._download(document.get("file_id", ""))
        if not path:
            self.send(chat_id, "download failed")
            return

        from ..core.sources import scan_path

        scan = scan_path(path)
        modules = resolve([pending[0]])
        if not modules:
            self.send(chat_id, f"no such module: {pending[0]}")
            return
        if len(pending) > 1:
            self.config.general.threads = int(pending[1])

        combos = scan.combos
        if not combos:
            self.send(chat_id, "no combos / cookies found in that file")
            return
        self.start_job(chat_id, modules, combos)
        self.send(chat_id, f"started · {len(combos)} combos · "
                           f"{', '.join(m.name for m in modules)} · "
                           f"threads {self.config.general.threads}"
                           + (f" · {scan.duplicates} dupes skipped" if scan.duplicates else ""))

    # -- job -------------------------------------------------------------- #
    def start_job(self, chat_id: int, modules, combos) -> None:
        if self.worker and self.worker.is_alive():
            self.send(chat_id, "a job is already running — /stop first")
            return
        from ..engine import Engine

        self.engine = Engine(self.config)
        self.chat_for_progress = chat_id
        self.stats = {}

        def run() -> None:
            stats = self.engine.run(modules, combos, threads=self.config.general.threads)
            self.stats = stats.as_dict()
            self.send(chat_id, f"<b>finished</b>\n{stats.line()}")
            hits = Path(self.config.general.output_dir) / (self.config.general.hits_file or "hits.txt")
            if hits.exists():
                self.send_file(chat_id, str(hits), "hits")

        self.worker = threading.Thread(target=run, daemon=True)
        self.worker.start()
        threading.Thread(target=self._progress_pusher, args=(chat_id,), daemon=True).start()

    def _progress_pusher(self, chat_id: int) -> None:
        while self.worker and self.worker.is_alive():
            time.sleep(10)
            if self.engine:
                progress: Progress = self.engine.progress()
                if progress.total:
                    self.send(
                        chat_id,
                        f"{progress.bar} {progress.percent:.1f}%\n"
                        f"{progress.done}/{progress.total} · valid {progress.valid} · "
                        f"hits {progress.hits} · err {progress.errors} · eta {progress.eta:.0f}s",
                    )

    def status_text(self) -> str:
        if not self.engine:
            return "idle"
        progress: Progress = self.engine.progress()
        if not progress.total:
            return "idle"
        return (f"{progress.bar} {progress.percent:.1f}%\n"
                f"{progress.done}/{progress.total} · valid {progress.valid} · "
                f"hits {progress.hits} · errors {progress.errors}")

    # -- loop ------------------------------------------------------------- #
    def run(self) -> None:
        me = self.api("getMe").get("result") or {}
        print(f"{APP_NAME} bot online as @{me.get('username', '?')}")
        while True:
            try:
                payload = self.api(
                    "getUpdates", offset=self.offset, timeout=30,
                    allowed_updates=["message"],
                )
            except Exception as exc:  # noqa: BLE001
                print(f"poll error: {type(exc).__name__}")
                time.sleep(3)
                continue
            for update in payload.get("result") or []:
                self.offset = max(self.offset, int(update.get("update_id", 0)) + 1)
                try:
                    self.handle(update)
                except Exception as exc:  # noqa: BLE001
                    print(f"handler error: {type(exc).__name__}: {exc}")


def main() -> int:
    SyntexBot(Config.load()).run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
