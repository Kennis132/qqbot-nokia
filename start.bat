@echo off
rem ============================================================
rem  bot-nokia 功能机 QQ 机器人前端（Nokia 220 4G / Opera Mini 4.4）
rem  用法：双击，或 start.bat [端口] [绑定地址]
rem  前提：data\config.json 里已填 appid 与 secret
rem  注意：本文件必须是 GBK(cp936) + CRLF，存成 UTF-8 会显示乱码
rem ============================================================
setlocal
chcp 936 >nul
cd /d "%~dp0"

set "PORT=%~1"
if "%PORT%"=="" set "PORT=8600"
set "HOST=%~2"
if "%HOST%"=="" set "HOST=127.0.0.1"

where python >nul 2>&1
if errorlevel 1 (
    echo [错误] 在 PATH 里找不到 python，请先装 Python 3.10+
    pause
    exit /b 1
)

if not exist "data\config.json" (
    echo [提示] 还没有 data\config.json
    echo        请把 config.example.json 复制成 data\config.json，
    echo        填入 AppID 与 AppSecret 后再启动。
    pause
    exit /b 1
)

echo ============================================================
echo   bot-nokia 零 JS QQ 机器人前端
echo   本机地址 http://%HOST%:%PORT%/
echo   收消息靠 WebSocket 出站连接，不需要公网 IP
echo   停止服务：在本窗口按 Ctrl+C
echo ============================================================
echo.

python src\app.py --host %HOST% --port %PORT%
echo.
echo [已退出] 若异常，看上面的报错信息。
pause
