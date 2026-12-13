@echo off
REM Blip launcher for Windows: starts the dashboard and opens it in the browser.
where python >nul 2>nul && (start "Blip" /min python "%~dp0server.py" --open) || (start "Blip" /min py -3 "%~dp0server.py" --open)
