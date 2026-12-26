@echo off
rem Shared by both installers: Python + private environment with the components.
where py >nul 2>nul
if errorlevel 1 (
  echo Installing Python...
  winget install -e --id Python.Python.3.13 --scope user --accept-source-agreements --accept-package-agreements
)
set "PY=py -3"
where py >nul 2>nul || set "PY="%LocalAppData%\Programs\Python\Python313\python.exe""
if not exist .venv\Scripts\python.exe %PY% -m venv .venv
if not exist .venv\Scripts\python.exe (
  echo.
  echo Python is missing. Install it from https://www.python.org/downloads/ and run this file again.
  exit /b 1
)
.venv\Scripts\python.exe -m pip install --disable-pip-version-check -r requirements.txt
if errorlevel 1 (
  echo.
  echo Installing components failed. Check the internet connection and run this file again.
  exit /b 1
)
exit /b 0
