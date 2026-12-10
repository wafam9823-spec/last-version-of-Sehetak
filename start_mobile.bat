@echo off
cd /d "%~dp0"
where cloudflared >nul 2>nul
if %errorlevel% neq 0 (
    echo.
    echo [!] cloudflared is not installed yet.
    echo Run: winget install Cloudflare.cloudflared
    pause
    exit /b 1
)
start "Sehatak Server" cmd /k "python main.py"
timeout /t 3 >nul
echo.
echo Starting Sehatak on fixed domain:
echo   https://sehataalex2030.dpdns.org
echo   https://sehataalex2030.dpdns.org/admin
echo.
cloudflared tunnel run --url http://127.0.0.1:8000 sehatak
pause