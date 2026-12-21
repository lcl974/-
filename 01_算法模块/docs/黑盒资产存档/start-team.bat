@echo off
chcp 65001 >nul
setlocal enabledelayedexpansion
cd /d "%~dp0"
title 业务系统

echo ================================================
echo   物流网络规划 · 业务系统
echo ================================================

if not exist ".env" (
    echo [ERR] 缺少 .env 配置文件，请从 .env.example 复制并填写
    pause
    exit /b 1
)

for /f "usebackq eol=# tokens=1,* delims==" %%a in (".env") do (
    if not "%%a"=="" set "%%a=%%b"
)

if "%TEAM_API_PORT%"=="" set TEAM_API_PORT=8765
if "%TEAM_FRONTEND_PORT%"=="" set TEAM_FRONTEND_PORT=5173
if "%OMNIROUTE_REMOTE_URL%"=="" set OMNIROUTE_REMOTE_URL=http://127.0.0.1:8801

rem 算法服务地址：本机模式下把容器名替换成 127.0.0.1
set OMNIROUTE_REMOTE_URL=%OMNIROUTE_REMOTE_URL:algorithm=127.0.0.1%
if "%OMNIROUTE_SOLVER%"=="" set OMNIROUTE_SOLVER=remote

echo 后端端口 : %TEAM_API_PORT%
echo 前端端口 : %TEAM_FRONTEND_PORT%
echo 算法服务 : %OMNIROUTE_REMOTE_URL%   （档位 %OMNIROUTE_REMOTE_TIER%）
echo.

if not exist "team\backend" (
    echo [ERR] 找不到 team\backend
    echo       请从 GitLab clone 业务系统三个仓到 team\ 目录：
    echo         git clone ^<backend 仓^>  team\backend
    echo         git clone ^<frontend 仓^> team\frontend
    pause
    exit /b 1
)

rem ── 找 Python ──
set PY=
for %%p in (python.exe) do if not defined PY set PY=%%~$PATH:p
if not defined PY if exist "C:\ProgramData\Anaconda3\python.exe" set PY=C:\ProgramData\Anaconda3\python.exe
if not defined PY (
    echo [ERR] 找不到 python.exe，请先安装 Python 3.11+ 并加入 PATH
    pause
    exit /b 1
)
echo Python   : %PY%
echo.

echo [1/2] 启动业务后端...
start "业务后端 %TEAM_API_PORT%" cmd /k "cd /d "%~dp0team\backend" && set PYTHONPATH=src && "%PY%" -m uvicorn omniroute.api:create_app --factory --app-dir src --host 0.0.0.0 --port %TEAM_API_PORT%"

timeout /t 5 /nobreak >nul

echo [2/2] 启动业务前端...
if exist "team\frontend\package.json" (
    start "业务前端 %TEAM_FRONTEND_PORT%" cmd /k "cd /d "%~dp0team\frontend" && npm run dev -- --port %TEAM_FRONTEND_PORT%"
) else (
    echo [WARN] 没有找到 team\frontend，只启动了后端
)

timeout /t 5 /nobreak >nul
echo.
echo 浏览器打开：http://localhost:%TEAM_FRONTEND_PORT%
start "" http://localhost:%TEAM_FRONTEND_PORT%

echo.
echo 本窗口可以关闭（两个服务在各自窗口里运行）
pause
