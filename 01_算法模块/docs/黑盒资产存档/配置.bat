@echo off
chcp 65001 >nul
setlocal enabledelayedexpansion
cd /d "%~dp0"
title 配置向导 - 物流网络规划算法独立版

echo ================================================================
echo   物流网络规划 · 算法独立版   配置向导
echo ================================================================
echo.
echo   这个向导只做一件事：帮你生成 .env 配置文件。
echo   需要向你们 DBA 要一个 Oracle 连接信息：
echo     用户名 / 密码 / 主机 / 端口 / 服务名
echo.

if exist ".env" (
    echo   [注意] 已存在 .env 文件
    set /p OW=   要覆盖它吗？(y/N):
    if /i not "!OW!"=="y" (
        echo   已取消，未做任何修改。
        pause
        exit /b 0
    )
    echo.
)

set "U="
set "P="
set "H="
set "PT="
set "S="

set /p U=   Oracle 用户名（例 omni_read）:
if "!U!"=="" (
    echo   [错误] 用户名不能为空
    pause
    exit /b 1
)
set /p P=   Oracle 密码:
if "!P!"=="" (
    echo   [错误] 密码不能为空
    pause
    exit /b 1
)
set /p H=   主机地址（例 10.188.9.222）:
if "!H!"=="" (
    echo   [错误] 主机不能为空
    pause
    exit /b 1
)
set /p PT=  端口（直接回车 = 1521）:
if "!PT!"=="" set "PT=1521"
set /p S=   服务名（例 ORCL）:
if "!S!"=="" (
    echo   [错误] 服务名不能为空
    pause
    exit /b 1
)

rem 通过环境变量传给 PowerShell，避免密码里的特殊字符被 cmd 吃掉
set "CFG_DSN=!U!:!P!@!H!:!PT!/!S!"
set "CFG_HAS_ALGO="
set /p CFG_HAS_ALGO=   算法服务也要直接连库吗？(y/N，默认 N，推荐不连):
if /i "!CFG_HAS_ALGO!"=="y" (set "CFG_DSN_ALGO=!CFG_DSN!") else (set "CFG_DSN_ALGO=")

if not exist ".env.example" (
    echo   [错误] 找不到 .env.example，请在完整交付包目录里运行
    pause
    exit /b 1
)
copy /y ".env.example" ".env" >nul

powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$p='.env'; $t=Get-Content -LiteralPath $p -Raw -Encoding UTF8;" ^
  "$a=$env:CFG_DSN_ALGO; if ($a) { $t=$t -replace '(?m)^SOLVERBOX_ORACLE_DSN=.*$', ('SOLVERBOX_ORACLE_DSN=' + $a) }" ^
  "$d=$env:CFG_DSN; $t=$t -replace '(?m)^OMNIROUTE_OMNI_DSN=.*$', ('OMNIROUTE_OMNI_DSN=' + $d);" ^
  "[System.IO.File]::WriteAllText((Resolve-Path $p), $t, (New-Object System.Text.UTF8Encoding($false)))"

if errorlevel 1 (
    echo.
    echo   [错误] 生成 .env 失败。请手动复制 .env.example 为 .env 并填写。
    pause
    exit /b 1
)

echo.
echo ================================================================
echo   已生成 .env
echo     Oracle 用户 : !U!
echo     连接串      : !H!:!PT!/!S!
echo     算法直连库  : !CFG_DSN_ALGO!
echo ================================================================
echo.
echo   下一步：
echo     · Windows 部署：双击 start-all.bat
echo     · Docker 部署 ：docker compose up -d
echo.
echo   提示：.env 里是明文口令，别提交进 Git、别发给别人。
echo.
pause
