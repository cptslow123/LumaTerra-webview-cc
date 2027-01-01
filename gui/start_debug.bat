@echo off
cd /d "%~dp0"
chcp 65001 >nul
python -u -m gui_app %*
pause
