#!/usr/bin/env bash
# Build a single-file Linux binary
set -e
python3 -m pip install -r requirements.txt pyinstaller
pyinstaller --noconfirm --onefile --name SyntexChecker \
  --hidden-import curl_cffi \
  --collect-submodules syntex \
  --add-data "config.example.json:." \
  main.py
echo "done: dist/SyntexChecker"
