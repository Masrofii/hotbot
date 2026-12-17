@echo off
REM Build a single-file SyntexChecker.exe
python -m pip install -r requirements.txt pyinstaller
pyinstaller --noconfirm --onefile --name SyntexChecker ^
  --hidden-import curl_cffi ^
  --collect-submodules syntex ^
  --add-data "config.example.json;." ^
  main.py
echo.
echo Done: dist\SyntexChecker.exe
pause
