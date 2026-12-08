param(
    [string]$McpHost = "127.0.0.1",
    [int]$McpPort = 8000,
    [string]$HubHost = "127.0.0.1",
    [int]$HubPort = 8443,
    [switch]$ContestLive
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$Python = Join-Path $RepoRoot ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $Python)) {
    throw "Clean venv not found at $Python. Create it with: uv venv --python 3.12 .venv; uv pip install --python .venv\Scripts\python.exe -e '.[test]' -r requirements.txt"
}

$env:LIVE_TRADING_ENABLED = "false"
$env:FUND_ACCOUNT_ID = "headway_contest"
$env:PHANTOM_ACCOUNTS_FILE = Join-Path $RepoRoot "config\accounts.toml"
$env:PYTHONPATH = if ($env:PYTHONPATH) { "$RepoRoot;$env:PYTHONPATH" } else { $RepoRoot }
$env:FUND_STATE_DIR = Join-Path $RepoRoot "fund_state"
$env:PHANTOM_MCP_TRANSPORT = "streamable-http"
$env:PHANTOM_MCP_HOST = $McpHost
$env:PHANTOM_MCP_PORT = [string]$McpPort
if (-not $env:MT5_MCP_URL) { $env:MT5_MCP_URL = "http://127.0.0.1:22346/mcp" }

if ($ContestLive) {
    $Verify = @'
from phantom_fund.mcp_server import FundService, LIVE_TRADING_ENABLED, LIVE_PROFILE, mt5_bridge
if not LIVE_TRADING_ENABLED or LIVE_PROFILE is None or LIVE_PROFILE.account_login != 201145482:
    raise SystemExit("contest live profile is not selected")
svc = FundService(profile=LIVE_PROFILE, live_enabled=True, mt5_bridge=mt5_bridge)
status = svc.verify_live_setup()
print("Verified Headway contest account " + str(status["account_login"]) + " on " + status["server"])
print("Balance: " + str(status["balance"]) + " " + status["currency"] + "; leverage: 1:" + str(status["leverage"]))
print("Verified Forex contracts: " + ", ".join(sorted(status["symbols"])))
'@
    $env:LIVE_TRADING_ENABLED = "true"
    $Verify | & $Python -
    if ($LASTEXITCODE -ne 0) {
        $env:LIVE_TRADING_ENABLED = "false"
        throw "Live startup verification failed; live trading remains disabled."
    }
} else {
    Write-Host "Contest live switch not supplied; starting in shadow mode."
}

$Logs = Join-Path $env:FUND_STATE_DIR "logs"
New-Item -ItemType Directory -Force -Path $Logs | Out-Null

if ($env:MT5_MCP_TOKEN) {
Write-Host "Checking Headway MT5 MCP at $env:MT5_MCP_URL ..."
$Probe = @'
import os, sys
from phantom_fund.bridge.mt5_mcp_client import MT5MCPClient
c = MT5MCPClient(mode="http", endpoint=os.environ["MT5_MCP_URL"], token=os.getenv("MT5_MCP_TOKEN"))
try:
    ok = c.connect()
    print("Headway MT5 MCP: " + ("CONNECTED" if ok else "NOT CONNECTED (shadow services will still start)"))
    print("Available tools: " + ", ".join(x.get("name", "") for x in c.list_tools()) if ok else "")
    sys.exit(0 if ok else 2)
except Exception as e:
    print("Headway MT5 MCP: NOT CONNECTED (" + str(e) + ")")
    sys.exit(2)
finally:
    c.close()
'@
$Probe | & $Python -
if ($LASTEXITCODE -ne 0) { Write-Warning "MT5 MCP is unavailable. Shadow services can start, but live data scans will return no terminal data." }
} else {
    Write-Host "MT5_MCP_TOKEN is not present in this shell; the verified local MetaTrader5 API is used by Phantom Fund."
}

$ExistingMcp = Get-NetTCPConnection -State Listen -LocalPort $McpPort -ErrorAction SilentlyContinue
if (-not $ExistingMcp) {
    $McpOut = Join-Path $Logs "mcp-server.out.log"
    $McpErr = Join-Path $Logs "mcp-server.err.log"
    $McpProcess = Start-Process -FilePath $Python -ArgumentList @("-m", "phantom_fund.mcp_server") `
        -WorkingDirectory $RepoRoot -WindowStyle Hidden -PassThru `
        -RedirectStandardOutput $McpOut -RedirectStandardError $McpErr
} else { $McpProcess = $null }

$ExistingHub = Get-NetTCPConnection -State Listen -LocalPort $HubPort -ErrorAction SilentlyContinue
if (-not $ExistingHub) {
    $HubOut = Join-Path $Logs "signal-hub.out.log"
    $HubErr = Join-Path $Logs "signal-hub.err.log"
    $HubProcess = Start-Process -FilePath $Python -ArgumentList @("-m", "uvicorn", "phantom_fund.hub_api:app", "--host", $HubHost, "--port", [string]$HubPort) `
        -WorkingDirectory $RepoRoot -WindowStyle Hidden -PassThru `
        -RedirectStandardOutput $HubOut -RedirectStandardError $HubErr
} else { $HubProcess = $null }

Start-Sleep -Seconds 2
if ($ContestLive) {
    try {
        $Health = Invoke-RestMethod -Uri "http://$HubHost`:$HubPort/health" -TimeoutSec 5
        if (-not $Health.live_trading_enabled) { throw "Signal Hub is not running in contest live mode." }
    } catch {
        throw "Signal Hub live verification failed: $($_.Exception.Message)"
    }
    $McpVerify = @'
import json, os
from urllib.request import Request, urlopen
url = "http://" + os.environ.get("PHANTOM_MCP_HOST", "127.0.0.1") + ":" + os.environ.get("PHANTOM_MCP_PORT", "8000") + "/mcp"
headers = {"Content-Type":"application/json", "Accept":"application/json, text/event-stream"}
def post(payload, session=None):
    h = dict(headers)
    if session: h.update({"Mcp-Session-Id":session, "MCP-Protocol-Version":"2025-03-26"})
    req = Request(url, data=json.dumps(payload).encode(), headers=h, method="POST")
    with urlopen(req, timeout=8) as response:
        raw = response.read().decode().strip()
        if "text/event-stream" in response.headers.get("Content-Type", ""):
            raw = "\n".join(line[5:].strip() for line in raw.splitlines() if line.startswith("data:"))
        return response.headers.get("Mcp-Session-Id"), json.loads(raw) if raw else {}
sid, initialized = post({"jsonrpc":"2.0", "id":1, "method":"initialize", "params":{"protocolVersion":"2025-03-26", "capabilities":{}, "clientInfo":{"name":"astro-desk-check", "version":"1"}}})
if "error" in initialized: raise SystemExit("FastMCP initialization failed")
post({"jsonrpc":"2.0", "method":"notifications/initialized", "params":{}}, sid)
_, listed = post({"jsonrpc":"2.0", "id":2, "method":"tools/list", "params":{}}, sid)
names = [tool.get("name") for tool in listed.get("result", {}).get("tools", [])]
required = {"scan_active_windows", "execute_approved_signal", "get_portfolio_status"}
if not required.issubset(names): raise SystemExit("FastMCP tools are incomplete")
print("FastMCP READY: " + ", ".join(sorted(required)))
'@
    $McpVerify | & $Python -
    if ($LASTEXITCODE -ne 0) { throw "Local FastMCP server verification failed." }
}
$ShieldStatus = [pscustomobject]@{
    Account = '201145482 (Headway Contest)'
    Baseline = '$60.31 USD'
    MaxRiskPerTrade = '$5.00 USD'
    DailyLossStop = '$30.00 USD'
    DrawdownKillSwitch = '$45.00 USD from starting balance'
    MaxOpenPositions = '1'
    MaxTradesPerWindow = '1'
    ForexSymbols = 'EURUSD, GBPUSD'
    LiveTrading = $env:LIVE_TRADING_ENABLED
}
Write-Host "\nPhantom Fund / ASTRO desk"
Write-Host "MCP: http://$McpHost`:$McpPort/mcp"
Write-Host "Signal Hub: http://$HubHost`:$HubPort (binds loopback by default; terminate TLS before remote access)"
$ShieldStatus | Format-List | Out-Host
if ($McpProcess) { Write-Host "FastMCP PID: $($McpProcess.Id)" } else { Write-Host "FastMCP: already listening" }
if ($HubProcess) { Write-Host "Signal Hub PID: $($HubProcess.Id)" } else { Write-Host "Signal Hub: already listening" }
Write-Host "Logs: $Logs"
