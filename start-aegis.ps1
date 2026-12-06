# start-aegis.ps1
# Single-operator AEGIS launcher (TimescaleDB + Redis + Live Binance public feed + Personal Signal Alerts)
param(
    [switch]$AutoStartFeed = $true,
    [int]$ApiPort = 8000
)

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$env:AEGIS_DATABASE_URL = if ($env:AEGIS_DATABASE_URL) { $env:AEGIS_DATABASE_URL } else { "postgresql://aegis:aegis@localhost:5433/aegis" }
$env:AEGIS_REDIS_URL = if ($env:AEGIS_REDIS_URL) { $env:AEGIS_REDIS_URL } else { "redis://localhost:6379/0" }
$env:AEGIS_ENABLE_STORAGE = "true"
$env:AEGIS_FEED_PROVIDER = if ($env:AEGIS_FEED_PROVIDER) { $env:AEGIS_FEED_PROVIDER } else { "binance" }
$env:AEGIS_FEED_SYMBOLS = if ($env:AEGIS_FEED_SYMBOLS) { $env:AEGIS_FEED_SYMBOLS } else { "BTCUSDT,ETHUSDT,SOLUSDT" }
$env:AEGIS_BINANCE_SPOT_BASE_URL = if ($env:AEGIS_BINANCE_SPOT_BASE_URL) { $env:AEGIS_BINANCE_SPOT_BASE_URL } else { "https://data-api.binance.vision" }
$env:AEGIS_AUTO_START_FEED = if ($AutoStartFeed) { "true" } else { "false" }

Write-Host "Starting AEGIS API on http://127.0.0.1:$ApiPort" -ForegroundColor Green
Write-Host "  Provider:   $env:AEGIS_FEED_PROVIDER ($env:AEGIS_BINANCE_SPOT_BASE_URL)"
Write-Host "  Symbols:    $env:AEGIS_FEED_SYMBOLS"
Write-Host "  Postgres:   $env:AEGIS_DATABASE_URL"
Write-Host "  Redis:      $env:AEGIS_REDIS_URL"
Write-Host "  Auto Feed:  $env:AEGIS_AUTO_START_FEED"

& .\.venv\Scripts\uvicorn.exe aegis.api.app:app --host 127.0.0.1 --port $ApiPort --reload
