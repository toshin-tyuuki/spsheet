@echo off
cd /d "%~dp0"
uv run --locked --no-sync python scripts/sample_ui.py
if errorlevel 1 pause
