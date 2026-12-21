@echo off
chcp 65001 >nul
cd /d "%~dp0"
title 停止全部服务

if exist ".env" (
    for /f "usebackq eol=# tokens=1,* delims==" %%a in (".env") do (
        if not "%%a"=="" set "%%a=%%b"
    )
)
if "%SOLVERBOX_PORT%"=="" set SOLVERBOX_PORT=8801
if "%TEAM_API_PORT%"=="" set TEAM_API_PORT=8765
if "%TEAM_FRONTEND_PORT%"=="" set TEAM_FRONTEND_PORT=5173

echo 正在停止服务...

rem ── 按可执行名清理算法服务 ──
taskkill /IM solverbox_entry.exe /F >nul 2>&1

rem ── 按端口清理业务后端 / 前端 ──
for %%P in (%SOLVERBOX_PORT% %TEAM_API_PORT% %TEAM_FRONTEND_PORT%) do (
    for /f "tokens=5" %%a in ('netstat -ano ^| findstr "LISTENING" ^| findstr ":%%P "') do (
        taskkill /PID %%a /F >nul 2>&1
        echo   已停止端口 %%P 的进程 PID %%a
    )
)

rem ── 关掉启动时开的窗口 ──
taskkill /FI "WINDOWTITLE eq 算法服务*" /F >nul 2>&1
taskkill /FI "WINDOWTITLE eq 业务*" /F >nul 2>&1

echo.
echo 全部已停止。
timeout /t 3 /nobreak >nul
exit /b 0
