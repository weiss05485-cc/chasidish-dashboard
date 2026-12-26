@echo off
cd /d "%~dp0"
call _python.bat || (pause & exit /b 1)
powershell -NoProfile -ExecutionPolicy Bypass -File _shortcut.ps1 -Name "Photo Station" -Script station_app.py
rem No Windows pop-up over the customer screen when a card is inserted.
reg add HKCU\Software\Microsoft\Windows\CurrentVersion\Explorer\AutoplayHandlers /v DisableAutoplay /t REG_DWORD /d 1 /f >nul
start "" .venv\Scripts\pythonw.exe station_app.py
echo.
echo Done. The customer screen is opening. Alt+F4 closes it.
pause
