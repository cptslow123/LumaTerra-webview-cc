@echo off
cd /d "%~dp0"
start "" /min pythonw -m gui_app %*
exit /b 0
