"""Command line frontend.

    syntex modules
    syntex run balance minecraft -f combos.txt -t 50
    syntex run all -f combos.txt --proxy-file proxies.txt
    syntex check minecraft user@outlook.com:pass
    syntex proxies --validate
    syntex config --init
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from typing import List, Optional

from ..config import Config, base_dir, load_combos, load_proxy_file
from ..core import GLOBAL_BUS, EventType
from ..models import Combo, Progress, Result, Status
from ..services import resolve, table
from ..version import APP_NAME, __version__

CLEAR = "\r\033[K"


def _out(text: str = "") -> None:
    sys.stdout.write(text + "\n")
    sys.stdout.flush()


def parse_combo_line(line: str, cookies: bool = False) -> Combo:
    line = (line or "").strip()
    if not line:
        return Combo(raw="")
    if cookies and ("=" in line or "\t" in line) and "@" in line:
        from ..core.cookies import parse_cookie_text

        jar, _ = parse_cookie_text(line)
        if jar:
            return Combo(raw=line, cookies=jar, email="")
    return Combo.parse(line)


def load_input(paths, cookies: bool = False) -> List[Combo]:
    """Load combos from files, folders or ``.zip`` archives (recursive)."""
    from ..core.sources import scan_paths

    if isinstance(paths, (str, Path)):
        paths = [paths]
    targets = [str(p) for p in paths if str(p or "").strip()]
    missing = [p for p in targets if not Path(p).expanduser().exists()]
    if missing:
        raise SystemExit(f"input not found: {', '.join(missing)}")
    scan = scan_paths(targets)
    if scan.duplicates:
        _out(f"  (deduped {scan.duplicates} duplicate line(s))")
    return scan.combos


def cmd_modules(_args) -> int:
    _out(table())
    return 0


def cmd_run(args) -> int:
    config = Config.load(args.config)
    if args.threads:
        config.general.threads = args.threads
    if args.timeout:
        config.general.timeout = args.timeout
    if args.proxy_file:
        config.proxy.enabled = True
        config.proxy.file = args.proxy_file
    if args.no_proxy:
        config.proxy.enabled = False
    if args.no_resume:
        config.general.resume = False
    if args.out:
        config.general.output_dir = args.out

    combos = load_input(args.file, cookies=any(m.needs_cookies or not m.needs_password
                                               for m in resolve(args.modules)))
    if not combos:
        _out("empty input file")
        return 1

    from ..engine import Engine

    engine = Engine(config)
    modules = resolve(args.modules)
    if not modules:
        _out("no such module — run `syntex modules`")
        return 1

    _out(f"{APP_NAME} {__version__} · {len(combos)} combos · modules: "
         f"{', '.join(m.name for m in modules)} · threads {config.general.threads}")

    last = {"t": 0.0}

    def on_progress(event) -> None:
        progress: Progress = event.payload
        now = time.time()
        if now - last["t"] < 0.25:
            return
        last["t"] = now
        sys.stdout.write(
            CLEAR + f"{progress.bar} {progress.percent:5.1f}%  "
            f"{progress.done}/{progress.total}  valid {progress.valid}  hits {progress.hits}  "
            f"err {progress.errors}  {progress.cpm:.0f} cpm  eta {progress.eta:.0f}s"
        )
        sys.stdout.flush()

    def on_result(event) -> None:
        result: Result = event.payload
        if result.status in (Status.HIT, Status.VALID):
            sys.stdout.write(CLEAR)
            _out("  ✓ " + result.line()[:200])

    GLOBAL_BUS.clear()
    GLOBAL_BUS.on(EventType.PROGRESS, on_progress)
    GLOBAL_BUS.on(EventType.RESULT, on_result)

    stats = engine.run(modules, combos, threads=config.general.threads)
    sys.stdout.write(CLEAR)
    _out("")
    _out("done — " + stats.line())
    paths = engine.storage.paths()
    _out(f"hits: {paths['hits']}")
    _out(f"journal: {paths['jsonl']}")
    return 0


def cmd_check(args) -> int:
    config = Config.load(args.config)
    if args.proxy_file:
        config.proxy.enabled = True
        config.proxy.file = args.proxy_file
    from ..engine import Engine

    engine = Engine(config)
    module = resolve([args.module])
    if not module:
        _out(f"no such module: {args.module}")
        return 1
    result = engine.run_one(module[0], parse_combo_line(args.combo,
                                                        cookies=module[0].needs_cookies))
    _out(result.line())
    if result.data:
        for key, value in result.data.items():
            _out(f"  {key}: {value}")
    return 0


def cmd_proxies(args) -> int:
    config = Config.load(args.config)
    from ..core import ProxyPool

    pool = ProxyPool(config.proxy, logger=_out)
    config.proxy.validate = not args.no_validate
    proxies = load_proxy_file(args.file) if args.file else None
    count = pool.load(proxies)
    stats = pool.stats()
    _out(f"pool: {stats['total']} loaded, {stats['live']} live")
    if args.dump and count:
        target = Path(args.dump)
        target.write_text("\n".join(pool.as_list()), encoding="utf-8")
        _out(f"saved to {target}")
    return 0 if count else 1


def cmd_config(args) -> int:
    config = Config.load(args.config)
    if args.init:
        path = config.save(args.config or (base_dir() / "config.json"))
        _out(f"config written: {path}")
        return 0
    import json

    _out(json.dumps(config.to_dict(), indent=2))
    return 0


def cmd_stats(args) -> int:
    config = Config.load(args.config)
    from ..storage import Storage

    storage = Storage(config.general.output_dir, resume=False)
    summary = storage.summary()
    if not summary:
        _out("no results yet")
        return 0
    for status, count in sorted(summary.items(), key=lambda kv: -kv[1]):
        _out(f"  {status:<10} {count}")
    _out(f"hits file: {storage.paths()['hits']}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="syntex", description=f"{APP_NAME} — unified account checker")
    parser.add_argument("--config", help="path to config.json")
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("modules", help="list modules").set_defaults(func=cmd_modules)

    run = sub.add_parser("run", help="check a combo file or folder")
    run.add_argument("modules", nargs="+", help="module names or 'all'")
    run.add_argument("-f", "--file", required=True, action="append",
                     help="combo file, .zip or folder (repeatable, scanned recursively)")
    run.add_argument("-t", "--threads", type=int)
    run.add_argument("--timeout", type=int)
    run.add_argument("--proxy-file")
    run.add_argument("--no-proxy", action="store_true")
    run.add_argument("--no-resume", action="store_true")
    run.add_argument("--out", help="results directory")
    run.set_defaults(func=cmd_run)

    check = sub.add_parser("check", help="check a single combo")
    check.add_argument("module")
    check.add_argument("combo")
    check.add_argument("--proxy-file")
    check.set_defaults(func=cmd_check)

    proxies = sub.add_parser("proxies", help="load / validate proxies")
    proxies.add_argument("--file")
    proxies.add_argument("--no-validate", action="store_true")
    proxies.add_argument("--dump")
    proxies.set_defaults(func=cmd_proxies)

    config = sub.add_parser("config", help="show or write config.json")
    config.add_argument("--init", action="store_true")
    config.set_defaults(func=cmd_config)

    sub.add_parser("stats", help="result summary").set_defaults(func=cmd_stats)
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        parser.print_help()
        return 0
    try:
        return int(args.func(args) or 0)
    except KeyboardInterrupt:
        _out("\nstopped")
        return 130
