@echo off
cd /d "%~dp0"
call _python.bat || (pause & exit /b 1)
powershell -NoProfile -ExecutionPolicy Bypass -File _shortcut.ps1 -Name "Photo Orders" -Script main_app.py
echo Windows will now ask permission to let the stations connect (port 8080, local network only).
powershell -NoProfile -Command "Start-Process netsh -Verb RunAs -Wait -ArgumentList 'advfirewall firewall add rule name=PhotoOrders dir=in action=allow protocol=TCP localport=8080 remoteip=localsubnet'"
start "" .venv\Scripts\pythonw.exe main_app.py
echo.
echo Done. The orders screen is opening.
pause
