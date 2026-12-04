@echo off
rem ============================================================
rem  bot-nokia 公网穿透（Cloudflare Quick Tunnel，免账号）
rem  前提：先双击 start.bat 把服务跑起来（默认端口 8600）
rem  注意：本文件必须是 GBK(cp936) + CRLF
rem  穿透用完即关；上线前务必设好 access_code
rem ============================================================
setlocal
chcp 936 >nul
cd /d "%~dp0"

set "PORT=%~1"
if "%PORT%"=="" set "PORT=8600"

if not exist "tools\quick_tunnel.py" (
    echo [错误] 找不到 tools\quick_tunnel.py
    pause
    exit /b 1
)

echo 正在为 127.0.0.1:%PORT% 申请临时公网地址...
python tools\quick_tunnel.py --port %PORT% --metrics-port 20301
pause
