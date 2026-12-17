@echo off
chcp 65001 >nul
cd /d "%~dp0code"
where pythonw >nul 2>nul
if %errorlevel%==0 (
    start "" pythonw app.py
) else (
    python app.py
    if errorlevel 1 pause
)
