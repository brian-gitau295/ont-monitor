@echo off
rem Stops the background ONT monitor (see stop_ont_monitor.ps1 for details).
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0stop_ont_monitor.ps1"
pause
