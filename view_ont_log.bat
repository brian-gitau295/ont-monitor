@echo off
rem Live view of the background monitor's activity. Close this window any time;
rem that does NOT stop the monitor itself.
cd /d "%~dp0"
powershell -NoProfile -Command "Get-Content ont_monitor.log -Tail 30 -Wait"
