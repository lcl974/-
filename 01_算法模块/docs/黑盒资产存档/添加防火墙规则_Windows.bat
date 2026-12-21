@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
title 添加防火墙规则

echo ================================================================
echo   物流网络规划 · 添加防火墙入站规则
echo ================================================================
echo.
echo   什么时候需要跑这个脚本？
echo.
echo   · 只在【跨机访问】时才需要：别的机器要访问本机的算法服务或业务系统
echo   · 如果是【同机部署】（算法 + 业务在一台机器，推荐形态），
echo     不需要跑这个脚本 —— 服务默认只听 127.0.0.1，本机直接用
echo.
echo   本脚本会为以下端口添加入站允许规则：
echo     TCP 8801  算法服务
echo     TCP 8765  业务后端
echo     TCP 5173  业务前端
echo.

net session >nul 2>&1
if errorlevel 1 (
    echo   [需要管理员权限] 请右键本文件 → 以管理员身份运行
    echo.
    pause
    exit /b 1
)

set /p GO=   确认添加？(y/N):
if /i not "%GO%"=="y" (
    echo   已取消。
    pause
    exit /b 0
)

echo.
netsh advfirewall firewall delete rule name="物流规划-算法服务 8801" >nul 2>&1
netsh advfirewall firewall delete rule name="物流规划-业务后端 8765" >nul 2>&1
netsh advfirewall firewall delete rule name="物流规划-业务前端 5173" >nul 2>&1

netsh advfirewall firewall add rule name="物流规划-算法服务 8801" dir=in action=allow protocol=TCP localport=8801
netsh advfirewall firewall add rule name="物流规划-业务后端 8765" dir=in action=allow protocol=TCP localport=8765
netsh advfirewall firewall add rule name="物流规划-业务前端 5173" dir=in action=allow protocol=TCP localport=5173

echo.
echo ================================================================
echo   规则已添加。验证方法：
echo     netsh advfirewall firewall show rule name="物流规划-算法服务 8801"
echo   删除方法（如以后不再需要对外）：
echo     netsh advfirewall firewall delete rule name="物流规划-算法服务 8801"
echo ================================================================
echo.
echo   注意：如果你是在【服务器】上部署，这一步必须先做。
echo   Windows Server 上防火墙弹窗不会出现，端口不开就是静默不通
echo   （本机 curl 正常、外面连不上，日志里也没有任何报错）。
echo.
pause
