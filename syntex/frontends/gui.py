"""Classic tkinter GUI (offline fallback — no browser, no extra dependency).

Launch with ``python main.py tkui``. The primary interface is
:mod:`syntex.frontends.webui` (``python main.py gui``); this one exists for
machines where a browser window is not wanted, and it shares the exact same
engine, sources loader and event bus.
"""
from __future__ import annotations

import queue
import threading
from pathlib import Path
from typing import List, Optional

try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
    HAS_TK = True
except Exception:  # pragma: no cover - headless box
    HAS_TK = False

from ..config import Config
from ..core import GLOBAL_BUS, EventType
from ..core.sources import describe, human_size, scan_path
from ..models import Combo, Progress, Result, Status
from ..services import infos, resolve

BG = "#0b0d14"
PANEL = "#12151f"
PANEL_2 = "#171b28"
LINE = "#232838"
FG = "#e6e9f2"
MUTED = "#7c849b"
ACCENT = "#7c5cff"
CYAN = "#22d3ee"
GREEN = "#34d399"
RED = "#f87171"
AMBER = "#fbbf24"


class SyntexGui:
    def __init__(self, config: Optional[Config] = None) -> None:
        if not HAS_TK:
            raise SystemExit(
                "tkinter is missing on this machine.\n"
                "  Debian/Ubuntu: sudo apt install python3-tk\n"
                "  Windows/macOS: reinstall Python with the tcl/tk option\n"
                "Use the Studio UI instead:  python main.py gui\n"
            )
        self.config = config or Config.load()
        self.root = tk.Tk()
        self.root.title("Syntex Checker")
        self.root.geometry("1180x760")
        self.root.minsize(980, 620)
        self.root.configure(bg=BG)

        self.events: "queue.Queue" = queue.Queue()
        self.engine = None
        self.worker: Optional[threading.Thread] = None
        self.combos: List[Combo] = []
        self.sources: List[str] = []
        self.threads_var = tk.StringVar(value=str(self.config.general.threads))
        self.proxy_var = tk.StringVar(value=self.config.proxy.file)
        self.path_var = tk.StringVar()
        self.status_var = tk.StringVar(value="idle")
        self.module_vars = {}
        self.stats_vars = {}

        self._style()
        self._build()
        GLOBAL_BUS.on_any(lambda event: self.events.put(event))
        self.root.after(120, self._pump)

    # -- theme ------------------------------------------------------------- #
    def _style(self) -> None:
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure(".", background=BG, foreground=FG, fieldbackground=PANEL_2,
                        bordercolor=LINE, lightcolor=PANEL, darkcolor=PANEL)
        style.configure("TFrame", background=BG)
        style.configure("Card.TFrame", background=PANEL, relief="flat")
        style.configure("TLabel", background=BG, foreground=FG)
        style.configure("Card.TLabel", background=PANEL, foreground=FG)
        style.configure("Muted.TLabel", background=PANEL, foreground=MUTED, font=("Segoe UI", 9))
        style.configure("Head.TLabel", background=PANEL, foreground=MUTED,
                        font=("Segoe UI", 9, "bold"))
        style.configure("Title.TLabel", background=BG, foreground=FG,
                        font=("Segoe UI", 15, "bold"))
        style.configure("TButton", background=PANEL_2, foreground=FG, borderwidth=0,
                        padding=(12, 7), font=("Segoe UI", 9))
        style.map("TButton", background=[("active", "#232838")])
        style.configure("Accent.TButton", background=ACCENT, foreground="#08090f",
                        font=("Segoe UI", 10, "bold"), padding=(18, 9))
        style.map("Accent.TButton", background=[("active", "#8f74ff")])
        style.configure("Danger.TButton", background="#3a1520", foreground="#fca5a5")
        style.configure("TEntry", fieldbackground=PANEL_2, foreground=FG, insertcolor=FG,
                        borderwidth=0, padding=7)
        style.configure("Treeview", background=PANEL, fieldbackground=PANEL, foreground=FG,
                        borderwidth=0, rowheight=25, font=("Consolas", 9))
        style.configure("Treeview.Heading", background=PANEL_2, foreground=MUTED,
                        borderwidth=0, font=("Segoe UI", 8, "bold"), padding=6)
        style.map("Treeview", background=[("selected", "#2a2350")])
        style.configure("Horizontal.TProgressbar", background=ACCENT, troughcolor=PANEL_2,
                        borderwidth=0, thickness=8)

    # -- layout ------------------------------------------------------------ #
    def _build(self) -> None:
        header = ttk.Frame(self.root, padding=(18, 14, 18, 8))
        header.pack(fill="x")
        ttk.Label(header, text="◈ Syntex Checker", style="Title.TLabel").pack(side="left")
        ttk.Label(header, text="  one engine · CLI · GUI · bot", foreground=MUTED,
                  background=BG).pack(side="left", pady=(6, 0))
        self.stop_btn = ttk.Button(header, text="■  Stop", style="Danger.TButton", command=self.stop,
                                   state="disabled")
        self.stop_btn.pack(side="right", padx=(8, 0))
        self.start_btn = ttk.Button(header, text="▶  Start", style="Accent.TButton", command=self.start)
        self.start_btn.pack(side="right")

        body = ttk.Frame(self.root, padding=(18, 4, 18, 8))
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=0)
        body.columnconfigure(1, weight=1)
        body.rowconfigure(0, weight=1)

        # ---- left: sources + modules ----
        left = ttk.Frame(body, style="Card.TFrame", padding=14)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 12))
        ttk.Label(left, text="INPUT SOURCES", style="Head.TLabel").pack(anchor="w")

        buttons = ttk.Frame(left, style="Card.TFrame")
        buttons.pack(fill="x", pady=(8, 6))
        ttk.Button(buttons, text="＋ Files", command=self.pick_files).pack(side="left")
        ttk.Button(buttons, text="🗂 Folder", command=self.pick_folder).pack(side="left", padx=5)

        entry_row = ttk.Frame(left, style="Card.TFrame")
        entry_row.pack(fill="x", pady=(0, 6))
        self.path_entry = ttk.Entry(entry_row, textvariable=self.path_var)
        self.path_entry.pack(side="left", fill="x", expand=True)
        self.path_entry.bind("<Return>", lambda _e: self.scan_typed())
        ttk.Button(entry_row, text="scan", width=6, command=self.scan_typed).pack(side="left", padx=(4, 0))

        self.src_list = tk.Listbox(left, height=6, bg=PANEL_2, fg=FG, bd=0,
                                   highlightthickness=0, selectbackground="#2a2350",
                                   font=("Consolas", 8), activestyle="none")
        self.src_list.pack(fill="x", pady=(0, 4))
        self.src_summary = ttk.Label(left, text="0 combos", style="Muted.TLabel")
        self.src_summary.pack(anchor="w")
        ttk.Button(left, text="Clear all", command=self.clear_sources).pack(anchor="w", pady=(6, 12))

        ttk.Separator(left, orient="horizontal").pack(fill="x", pady=(0, 10))
        ttk.Label(left, text="CHECKERS", style="Head.TLabel").pack(anchor="w")
        grid = ttk.Frame(left, style="Card.TFrame")
        grid.pack(fill="x", pady=(6, 6))
        for index, info in enumerate(infos()):
            var = tk.BooleanVar(value=info.name in ("account", "minecraft"))
            self.module_vars[info.name] = var
            tk.Checkbutton(
                grid, text=f" {info.label}", variable=var, bg=PANEL, fg=FG,
                activebackground=PANEL, activeforeground=FG, selectcolor=PANEL_2,
                highlightthickness=0, bd=0, anchor="w", font=("Segoe UI", 9),
            ).grid(row=index // 2, column=index % 2, sticky="w", padx=(0, 8))
        ttk.Button(left, text="all / none", command=self.toggle_all).pack(anchor="w")

        ttk.Separator(left, orient="horizontal").pack(fill="x", pady=10)
        row = ttk.Frame(left, style="Card.TFrame")
        row.pack(fill="x")
        ttk.Label(row, text="threads", style="Muted.TLabel").pack(side="left")
        ttk.Spinbox(row, from_=1, to=500, width=5, textvariable=self.threads_var,
                    bg=PANEL_2, fg=FG, bd=0, buttonbackground=PANEL_2).pack(side="left", padx=6)
        ttk.Label(row, text="proxies", style="Muted.TLabel").pack(side="left", padx=(8, 4))
        ttk.Entry(row, textvariable=self.proxy_var, width=14).pack(side="left", fill="x", expand=True)
        ttk.Button(row, text="…", width=3, command=self.pick_proxies).pack(side="left", padx=3)

        # ---- right: stats + results + log ----
        right = ttk.Frame(body, style="Card.TFrame", padding=14)
        right.grid(row=0, column=1, sticky="nsew")

        stats = ttk.Frame(right, style="Card.TFrame")
        stats.pack(fill="x")
        for key, label, color in (
            ("total", "TOTAL", MUTED), ("done", "DONE", CYAN), ("valid", "VALID", GREEN),
            ("hits", "HITS", AMBER), ("errors", "ERRORS", RED), ("cpm", "CPM", ACCENT),
        ):
            card = tk.Frame(stats, bg=PANEL_2, padx=12, pady=8,
                            highlightbackground=LINE, highlightthickness=1)
            card.pack(side="left", fill="x", expand=True, padx=(0, 6))
            tk.Label(card, text=label, bg=PANEL_2, fg=MUTED,
                     font=("Segoe UI", 7, "bold")).pack(anchor="w")
            var = tk.StringVar(value="0")
            self.stats_vars[key] = var
            tk.Label(card, textvariable=var, bg=PANEL_2, fg=color,
                     font=("Segoe UI", 15, "bold")).pack(anchor="w")

        self.progress = ttk.Progressbar(right, maximum=100)
        self.progress.pack(fill="x", pady=(12, 4))
        self.counter = ttk.Label(right, text="0 / 0 · idle", style="Muted.TLabel")
        self.counter.pack(anchor="w")

        panes = ttk.Panedwindow(right, orient="vertical")
        panes.pack(fill="both", expand=True, pady=(10, 0))

        tree_frame = ttk.Frame(panes)
        columns = ("email", "module", "status", "detail", "t")
        self.tree = ttk.Treeview(tree_frame, columns=columns, show="headings", height=12)
        for name, width in (("email", 260), ("module", 100), ("status", 90), ("detail", 340), ("t", 50)):
            self.tree.heading(name, text=name.upper())
            self.tree.column(name, width=width, anchor="w")
        self.tree.tag_configure("hit", foreground=GREEN)
        self.tree.tag_configure("valid", foreground=CYAN)
        self.tree.tag_configure("bad", foreground=RED)
        self.tree.tag_configure("warn", foreground=AMBER)
        scroll = ttk.Scrollbar(tree_frame, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        panes.add(tree_frame, weight=3)

        log_frame = ttk.Frame(panes)
        self.log = tk.Text(log_frame, bg="#070910", fg="#c3cadb", insertbackground=FG, height=8,
                           relief="flat", wrap="word", font=("Consolas", 8), bd=0, padx=10, pady=8)
        log_scroll = ttk.Scrollbar(log_frame, command=self.log.yview)
        self.log.configure(yscrollcommand=log_scroll.set)
        self.log.pack(side="left", fill="both", expand=True)
        log_scroll.pack(side="right", fill="y")
        panes.add(log_frame, weight=2)

        ttk.Label(self.root, textvariable=self.status_var, foreground=MUTED, background=BG,
                  padding=(20, 4)).pack(fill="x")

        self.write_log("ready · drop a folder in the box above or paste a path")

    # -- sources ----------------------------------------------------------- #
    def _add_paths(self, paths: List[str]) -> None:
        added = 0
        for path in paths:
            scan = scan_path(path)
            for item in scan.items:
                label = f"{'🗂' if item.kind == 'folder' else '📄'} {item.name} · {item.count}"
                self.src_list.insert("end", label)
                self.sources.append(path)
            if scan.combos:
                self.combos.extend(scan.combos)
                added += len(scan.combos)
                self.write_log(f"+{len(scan.combos)} from {Path(path).name}"
                               + (f" ({scan.duplicates} dupes)" if scan.duplicates else ""))
            else:
                self.write_log(f"no combos found in {path}", "warn")
        summary = describe(self.combos)
        self.src_summary.configure(
            text=f"{summary['total']} lines · {summary['combos']} combos · "
                 f"{summary['cookies']} cookies · {summary['codes']} codes"
        )
        self.status_var.set(f"loaded {summary['total']} inputs" if added else "nothing new")

    def pick_files(self) -> None:
        paths = filedialog.askopenfilenames(
            title="combo files",
            filetypes=[("combo / cookie files", "*.txt *.json *.csv *.zip"), ("all files", "*.*")],
        )
        if paths:
            self._add_paths(list(paths))

    def pick_folder(self) -> None:
        path = filedialog.askdirectory(title="folder with combo files (recursive)")
        if path:
            self._add_paths([path])

    def scan_typed(self) -> None:
        value = self.path_var.get().strip().strip('"')
        if not value:
            return
        if not Path(value).expanduser().exists():
            messagebox.showwarning("Syntex", f"path not found:\n{value}")
            return
        self._add_paths([value])
        self.path_var.set("")

    def clear_sources(self) -> None:
        self.combos.clear()
        self.sources.clear()
        self.src_list.delete(0, "end")
        self.src_summary.configure(text="0 combos")

    def toggle_all(self) -> None:
        target = not all(v.get() for v in self.module_vars.values())
        for var in self.module_vars.values():
            var.set(target)

    def pick_proxies(self) -> None:
        path = filedialog.askopenfilename(title="proxy list",
                                          filetypes=[("text", "*.txt"), ("all", "*.*")])
        if path:
            self.proxy_var.set(path)

    # -- run --------------------------------------------------------------- #
    def start(self) -> None:
        if self.worker and self.worker.is_alive():
            return
        if not self.combos:
            messagebox.showwarning("Syntex", "Add a combo file or folder first")
            return
        names = [name for name, var in self.module_vars.items() if var.get()]
        if not names:
            messagebox.showwarning("Syntex", "Select at least one module")
            return

        self.config.general.threads = int(self.threads_var.get() or 25)
        if self.proxy_var.get().strip():
            self.config.proxy.enabled = True
            self.config.proxy.file = self.proxy_var.get().strip()

        modules = resolve(names)
        from ..engine import Engine

        self.engine = Engine(self.config)
        self.tree.delete(*self.tree.get_children())
        self.start_btn.configure(state="disabled")
        self.stop_btn.configure(state="normal")
        self.status_var.set("running…")
        self.write_log(f"start · {len(self.combos)} inputs · {', '.join(names)}")

        combos = list(self.combos)
        self.worker = threading.Thread(
            target=lambda: self.engine.run(modules, combos, threads=self.config.general.threads),
            daemon=True,
        )
        self.worker.start()

    def stop(self) -> None:
        if self.engine:
            self.engine.cancel()
            self.write_log("stopping…", "warn")

    # -- event pump -------------------------------------------------------- #
    def _pump(self) -> None:
        while True:
            try:
                event = self.events.get_nowait()
            except queue.Empty:
                break
            self._handle(event)
        self.root.after(120, self._pump)

    def _handle(self, event) -> None:
        if event.type == EventType.PROGRESS:
            progress: Progress = event.payload
            self.progress.configure(value=progress.percent)
            for key, value in (("total", progress.total), ("done", progress.done),
                               ("valid", progress.valid), ("hits", progress.hits),
                               ("errors", progress.errors), ("cpm", int(progress.cpm))):
                self.stats_vars[key].set(str(value))
            self.counter.configure(
                text=f"{progress.done}/{progress.total} · {progress.percent:.1f}% · "
                     f"{progress.cpm:.0f} cpm · eta {progress.eta:.0f}s"
            )
        elif event.type == EventType.RESULT:
            result: Result = event.payload
            tag = ("hit" if result.status == Status.HIT else
                   "valid" if result.status == Status.VALID else
                   "bad" if result.status in (Status.ERROR, Status.INVALID) else "warn")
            self.tree.insert("", 0, values=(
                (result.email or result.combo)[:60], result.module, result.status,
                (result.detail or "")[:120], f"{result.duration:.1f}",
            ), tags=(tag,))
        elif event.type == EventType.LOG:
            payload = event.payload or {}
            self.write_log(str(payload.get("message", "")), payload.get("level", "info"))
        elif event.type in (EventType.FINISHED, EventType.CANCELLED):
            stats = event.payload or {}
            self.status_var.set(
                f"done · {stats.get('done', 0)}/{stats.get('total', 0)} · "
                f"valid {stats.get('valid', 0)} · hits {stats.get('hits', 0)} · "
                f"{stats.get('cpm', 0)} cpm"
            )
            self.write_log(f"finished · {stats.get('done', 0)} checked", "ok")
            self.start_btn.configure(state="normal")
            self.stop_btn.configure(state="disabled")

    def write_log(self, message: str, level: str = "info") -> None:
        self.log.insert("end", f"  {message}\n")
        self.log.see("end")

    def run(self) -> None:
        self.root.mainloop()


def main() -> int:
    SyntexGui(Config.load()).run()
    return 0
