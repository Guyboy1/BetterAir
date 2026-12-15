@echo off
setlocal
title BetterAir - Tablet Setup Server
cd /d "%~dp0"

echo ============================================================
echo   BetterAir - tablet setup server
echo ============================================================
echo.

rem --- Python check ---------------------------------------------------------
where python >nul 2>nul
if errorlevel 1 (
  echo ERROR: Python not found.
  echo Install it from https://www.python.org/downloads/
  echo IMPORTANT: tick "Add python.exe to PATH" during install,
  echo then double-click this file again.
  pause
  exit /b 1
)

rem --- Detect this PC's LAN IP (no hardcoded addresses) ----------------------
set "IP="
for /f "usebackq delims=" %%i in (`powershell -NoProfile -Command "(Get-NetIPAddress -AddressFamily IPv4 ^| Where-Object { $_.IPAddress -notlike '127.*' -and $_.IPAddress -notlike '169.254.*' } ^| Sort-Object InterfaceMetric ^| Select-Object -First 1).IPAddress"`) do set "IP=%%i"
if "%IP%"=="" set "IP=localhost"

rem --- Rebuild the transfer bundle (tar ships with Windows 10/11) -------------
echo Building transfer bundle...
cd ..
tar --no-xattrs -czf BetterAir\betterair-transfer.tar.gz BetterAir/server.py BetterAir/static BetterAir/myplace.json BetterAir/requirements.txt BetterAir/requirements-ish.txt BetterAir/README.md BetterAir/setup-termux.sh BetterAir/start-betterair.sh BetterAir/scan-inverters.py BetterAir/setup.html
if errorlevel 1 (
  echo ERROR: could not build the bundle. Windows 10 1803+ includes tar;
  echo on older systems install tar or use the manual steps in README.md.
  cd BetterAir
  pause
  exit /b 1
)
cd BetterAir

echo.
echo ============================================================
echo   On the tablet's browser, open:
echo.
echo       http://%IP%:8000/setup.html
echo.
echo   Then tap Copy on each command and paste into Termux.
echo ============================================================
echo.
echo   Keep this window open while you set up the tablet.
echo   Close it to stop the setup server.
echo.

start "" "http://%IP%:8000/setup.html"
python -m http.server 8000 --bind 0.0.0.0
pause