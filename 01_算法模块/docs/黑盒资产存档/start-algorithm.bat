@echo off
chcp 65001 >nul
setlocal enabledelayedexpansion
cd /d "%~dp0"
title 算法服务 8801

echo ================================================
echo   物流网络规划 · 算法服务
echo ================================================

if not exist ".env" (
    echo [ERR] 缺少 .env 配置文件
    echo       请复制 .env.example 为 .env 并填写
    pause
    exit /b 1
)

rem ── 加载 .env（跳过 # 注释行）──
for /f "usebackq eol=# tokens=1,* delims==" %%a in (".env") do (
    if not "%%a"=="" set "%%a=%%b"
)

if "%SOLVERBOX_PORT%"=="" set SOLVERBOX_PORT=8801
if "%SOLVERBOX_HOME%"=="" set SOLVERBOX_HOME=.\algorithm\runtime

if not exist "%SOLVERBOX_HOME%" mkdir "%SOLVERBOX_HOME%"

echo 端口    : %SOLVERBOX_PORT%
echo 运行时  : %SOLVERBOX_HOME%
echo Oracle  : %SOLVERBOX_ORACLE_DSN%
echo.

set EXE=.\algorithm\solverbox_entry.exe
if not exist "%EXE%" (
    echo [ERR] 找不到算法服务程序：%EXE%
    echo       请从 GitLab Release 附件下载并解压到 algorithm\ 目录
    pause
    exit /b 1
)

echo 正在启动...（关闭本窗口即停止服务）
echo.
"%EXE%"

echo.
echo [服务已退出] 退出码 %ERRORLEVEL%
pause
