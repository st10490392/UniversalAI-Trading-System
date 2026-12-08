param(
    [string]$McpHost = "127.0.0.1",
    [int]$McpPort = 8000,
    [string]$HubHost = "127.0.0.1",
    [int]$HubPort = 8443
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$Python = Join-Path $RepoRoot ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $Python)) {
    throw "Clean venv not found at $Python. Create it with: uv venv --python 3.12 .venv; uv pip install --python .venv\Scripts\python.exe -e '.[test]' -r requirements.txt"
}

# This launcher always starts paper/shadow services; a separate operator change
# is required before enabling live trading.
$env:LIVE_TRADING_ENABLED = "false"
$env:FUND_STATE_DIR = Join-Path $RepoRoot "fund_state"
$env:PHANTOM_MCP_TRANSPORT = "streamable-http"
$env:PHANTOM_MCP_HOST = $McpHost
$env:PHANTOM_MCP_PORT = [string]$McpPort
if (-not $env:MT5_MCP_URL) { $env:MT5_MCP_URL = "http://127.0.0.1:22346/mcp" }

$Logs = Join-Path $env:FUND_STATE_DIR "logs"
New-Item -ItemType Directory -Force -Path $Logs | Out-Null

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
$ShieldStatus = [pscustomobject]@{
    Baseline = '$5,000'
    RiskPerTrade = '0.25% ($12.50 baseline)'
    DailyLossCap = '1% ($50 baseline)'
    DrawdownKillSwitch = '5% ($250 baseline)'
    LiveTrading = $env:LIVE_TRADING_ENABLED
}
Write-Host "\nPhantom Fund / ASTRO desk"
Write-Host "MCP: http://$McpHost`:$McpPort/mcp"
Write-Host "Signal Hub: http://$HubHost`:$HubPort (binds loopback by default; terminate TLS before remote access)"
$ShieldStatus | Format-List | Out-Host
if ($McpProcess) { Write-Host "FastMCP PID: $($McpProcess.Id)" } else { Write-Host "FastMCP: already listening" }
if ($HubProcess) { Write-Host "Signal Hub PID: $($HubProcess.Id)" } else { Write-Host "Signal Hub: already listening" }
Write-Host "Logs: $Logs"
