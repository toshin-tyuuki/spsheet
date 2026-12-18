@echo off
cd /d "%~dp0"
uv run --locked --no-sync spsheet-auto manage
if errorlevel 1 pause
