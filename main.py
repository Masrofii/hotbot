#!/usr/bin/env python3
"""Syntex Checker — one engine, three frontends.

    python main.py                      # interactive menu (CLI)
    python main.py gui                  # Studio GUI (browser, 127.0.0.1)
    python main.py gui --port 9000      # pick the port yourself
    python main.py tkui                 # classic tkinter window (offline)
    python main.py bot                  # Telegram bot (needs bot.token)
    python main.py modules              # list checkers
    python main.py run account balance -f combos.txt -t 50
    python main.py run all -f ./combos  # a folder works too (recursive)
    python main.py check minecraft user@outlook.com:pass

Everything shares ``syntex/`` — there is no second implementation anywhere.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from syntex.version import APP_NAME, BANNER, __version__  # noqa: E402


def interactive() -> int:
    from syntex.config import Config
    from syntex.services import table

    print(BANNER)
    print(table())
    print()
    print("1) run a combo file / folder   2) check one combo   3) list modules")
    print("4) launch Studio (GUI)         5) start Telegram bot  6) write config.json")
    choice = input("\n> ").strip()

    if choice == "1":
        module = input("module (or 'all'): ").strip() or "all"
        path = input("combo file or folder: ").strip()
        threads = input("threads [25]: ").strip() or "25"
        from syntex.frontends.cli import main as cli_main

        return cli_main(["run", module, "-f", path, "-t", threads])
    if choice == "2":
        module = input("module: ").strip()
        combo = input("combo: ").strip()
        from syntex.frontends.cli import main as cli_main

        return cli_main(["check", module, combo])
    if choice == "3":
        print(table())
        return 0
    if choice == "4":
        from syntex.frontends.webui import main as studio_main

        return studio_main()
    if choice == "5":
        from syntex.frontends.bot import main as bot_main

        return bot_main()
    if choice == "6":
        config = Config.load()
        print("config written:", config.save())
        return 0
    print("nothing to do")
    return 0


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        return interactive()

    command = argv[0].lower()
    if command in ("gui", "studio", "web"):
        from syntex.frontends.webui import main as studio_main

        port = 8733
        open_browser = "--no-browser" not in argv
        if "--port" in argv:
            try:
                port = int(argv[argv.index("--port") + 1])
            except (IndexError, ValueError):
                port = 8733
        return studio_main(port=port, open_browser=open_browser)
    if command in ("tkui", "tk", "classic"):
        from syntex.frontends.gui import main as gui_main

        return gui_main()
    if command == "bot":
        from syntex.frontends.bot import main as bot_main

        return bot_main()
    if command in ("version", "-v", "--version"):
        print(f"{APP_NAME} {__version__}")
        return 0

    from syntex.frontends.cli import main as cli_main

    return cli_main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
