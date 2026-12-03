@echo off
rem 啟動無人機足球區網連線伺服器（在主機電腦執行；需要已安裝 Python 3）
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
cd /d "%~dp0"
where py >nul 2>nul
if %errorlevel%==0 (
    py -3 lan_server.py %*
) else (
    python lan_server.py %*
)
pause
