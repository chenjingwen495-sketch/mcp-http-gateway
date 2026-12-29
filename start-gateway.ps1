# ============================================================
# MCP HTTP Gateway - Windows Startup Script
# Keep this window open to keep the service running; close to stop.
# ============================================================

$ErrorActionPreference = "Stop"
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch {}

$dir = $PSScriptRoot
$configPath = if ($env:GATEWAY_CONFIG) { $env:GATEWAY_CONFIG } else { Join-Path $dir "gateway-config.json" }

if (-not (Test-Path $configPath)) {
    Write-Host "[ERROR] Config file not found: $configPath" -ForegroundColor Red
    Write-Host "[HINT]  Copy gateway-config.example.json to gateway-config.json and configure your read-only DB credentials." -ForegroundColor Yellow
    Read-Host "Press Enter to exit"
    exit 1
}

$cmd = Get-Command python -ErrorAction SilentlyContinue
if (-not $cmd) {
    $cmd = Get-Command py -ErrorAction SilentlyContinue
}
if (-not $cmd) {
    Write-Host "[ERROR] Python not found in PATH. Please install Python 3.10+ first." -ForegroundColor Red
    Read-Host "Press Enter to exit"
    exit 1
}

Write-Host "[INFO] Starting MCP HTTP Gateway (Python: $($cmd.Source)) ..." -ForegroundColor Cyan
& $cmd.Source -u (Join-Path $dir "mcp-http-gateway.py")
