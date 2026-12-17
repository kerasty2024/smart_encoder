@echo off
setlocal
uv sync
uv run python -O "%~dp0main.py" --processes 4 --move-raw-file --not-rename %*
pause
