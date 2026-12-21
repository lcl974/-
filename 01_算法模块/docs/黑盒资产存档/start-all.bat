@echo off
chcp 65001 >nul
setlocal enabledelayedexpansion
cd /d "%~dp0"
title 一键启动

echo ================================================
echo   物流网络规划 · 算法独立版  一键启动
echo   服务A 算法 8801 ｜ 服务B 业务 8765 + 5173
echo ================================================

if not exist ".env" (
    echo [ERR] 缺少 .env，请复制 .env.example 为 .env 并填写
    pause
    exit /b 1
)
for /f "usebackq eol=# tokens=1,* delims==" %%a in (".env") do (
    if not "%%a"=="" set "%%a=%%b"
)
if "%SOLVERBOX_PORT%"=="" set SOLVERBOX_PORT=8801
if "%TEAM_API_PORT%"=="" set TEAM_API_PORT=8765
if "%TEAM_FRONTEND_PORT%"=="" set TEAM_FRONTEND_PORT=5173

rem ── 步骤 1：算法服务 ──
echo.
echo [1/3] 启动算法服务（端口 %SOLVERBOX_PORT%）...
if not exist ".\algorithm\solverbox_entry.exe" (
    echo [ERR] 找不到 .\algorithm\solverbox_entry.exe
    echo       请从 GitLab Release 附件下载并解压到 algorithm\ 目录
    pause
    exit /b 1
)
start "算法服务 %SOLVERBOX_PORT%" /min "%~dp0start-algorithm.bat"

rem ── 步骤 2：等健康检查通过 ──
echo [2/3] 等待算法服务就绪（最多 90 秒）...
set OK=
for /l %%i in (1,1,45) do (
    if not defined OK (
        curl -s -m 2 "http://127.0.0.1:%SOLVERBOX_PORT%/v1/health" 2>nul | findstr /c:"\"status\":\"ok\"" >nul 2>&1
        if !errorlevel! equ 0 (
            set OK=1
            echo       就绪（第 %%i 次探测）
        ) else (
            timeout /t 2 /nobreak >nul
        )
    )
)
if not defined OK (
    echo [ERR] 算法服务 90 秒内未就绪
    echo       查看「算法服务」窗口的报错；或手动运行 start-algorithm.bat 排查
    pause
    exit /b 1
)

rem ── 步骤 3：业务系统 ──
echo [3/3] 启动业务系统...
start "业务系统" "%~dp0start-team.bat"

echo.
echo ================================================
echo   全部已启动
echo   算法服务 : http://127.0.0.1:%SOLVERBOX_PORT%/v1/health
echo   业务后端 : http://127.0.0.1:%TEAM_API_PORT%/health
echo   页面     : http://localhost:%TEAM_FRONTEND_PORT%
echo ================================================
echo  停止：双击 stop-all.bat
echo.
timeout /t 8 /nobreak >nul
start "" http://localhost:%TEAM_FRONTEND_PORT%
exit /b 0
