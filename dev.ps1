# Starts ShopLite (8001, all faults on) and the SentinelAPI backend + UI (8000).
$env:SHOPLITE_FAULTS = if ($env:SHOPLITE_FAULTS) { $env:SHOPLITE_FAULTS } else { "F1,F2,F3,F4" }
$shop = Start-Process -PassThru -NoNewWindow uv -ArgumentList "run","uvicorn","target_api.shoplite:app","--port","8001"
Write-Host "SentinelAPI UI -> http://localhost:8000" -ForegroundColor Cyan
try { uv run uvicorn server.main:app --port 8000 } finally { Stop-Process -Id $shop.Id -ErrorAction SilentlyContinue }
