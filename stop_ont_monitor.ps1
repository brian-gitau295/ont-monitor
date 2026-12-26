# Stops the background ONT monitor and cleans up ONLY the headless Chrome /
# chromedriver processes it started. Your own Chrome windows are not touched.

Get-CimInstance Win32_Process |
    Where-Object { $_.Name -like 'python*' -and $_.CommandLine -like '*ont_monitor.py*' } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force }

Get-Process chromedriver -ErrorAction SilentlyContinue | Stop-Process -Force

Get-CimInstance Win32_Process -Filter "Name='chrome.exe'" |
    Where-Object { $_.CommandLine -like '*--headless*' } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force }

Write-Host 'ONT monitor stopped (if it was running).'
