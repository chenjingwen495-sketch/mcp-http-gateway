@echo off
chcp 65001 >nul
title MCP HTTP Gateway (8787)

netstat -ano | findstr LISTENING | findstr ":8787" >nul 2>&1
if %errorlevel%==0 (
    echo [WARN] Port 8787 is already in use - gateway may already be running.
    pause
    exit /b 1
)

powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0start-gateway.ps1"
if errorlevel 1 pause
