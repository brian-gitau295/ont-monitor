@echo off
rem Starts the ONT monitor in the BACKGROUND with no window.
rem Once this has run you can close VS Code / PowerShell and use the laptop normally.
cd /d "%~dp0"

rem pythonw.exe = Python without a console window. Path matches your Python 3.13 install;
rem falls back to whatever "pythonw" is on PATH if that exact path doesn't exist.
set "PYW=C:\Users\HP\AppData\Local\Programs\Python\Python313\pythonw.exe"
if not exist "%PYW%" set "PYW=pythonw"

start "" "%PYW%" "%~dp0ont_monitor.py" --loop 300 --background

echo ONT monitor started in the background (reading every 5 minutes).
echo   Readings : %~dp0ont_optical_log.csv
echo   Activity : %~dp0ont_monitor.log
echo   To stop  : run stop_ont_monitor.bat
timeout /t 5 >nul
