# Phantom Fund + ASTRO setup

## Install and run shadow mode

1. Use Python 3.11 or newer. Install `pip install .` (or `pip install -e '.[test]'` for development; `requirements-astro.txt` is also provided). The root `requirements.txt` remains for the existing application.
2. Copy `config/accounts.toml` and `config/calendar.toml` into your deployment and adjust account values and dated high impact USD releases.
3. Keep `LIVE_TRADING_ENABLED=false`. Start the MCP process with `python -m phantom_fund.mcp_server`; configure Hermes from `hermes_astro/config.snippet.yaml` and load the skill at `hermes_astro/skills/phantom-smc-coordinator/SKILL.md`.
4. Supply a trusted data provider that exports MT5 candles and contract specifications. The included exporter falls back to injected fixtures when the Windows MetaTrader5 package is unavailable.
5. Run the hub with `uvicorn phantom_fund.hub_api:app --host 127.0.0.1 --port 8443`. Place it behind a TLS reverse proxy before exposing it off-host. Set one `HUB_TOKEN_<account>` environment variable per receiver account. Add the hub URL to the MT5 terminal's allowed WebRequest URLs.
6. Compile `mql5/ASTRO_Signal_Receiver.mq5` in MetaEditor, configure its account token, and attach it to the intended chart. The receiver's `EnableExecution` input is false by default; turn it on only after the live gate and account are approved. It places pending limit orders with the supplied bracket.

## Live trading gate

Live trading is disabled unless `LIVE_TRADING_ENABLED=true` and an enabled MT5 bridge is explicitly injected. Configure credentials through a secret store, not source control. Test with a demo account first. Every order is subject to the deterministic Shield; ASTRO rationale is audit text only. The default state directory contains shadow fills and session notes.

The included calendar supports timezone-aware dated events. The TOML also documents recurring NFP/CPI/FOMC release families; update the dated event list from a verified calendar before each month. The package does not make release dates up.

## Headway data connection and Windows desk

`phantom_fund.bridge.mt5_mcp_client.MT5MCPClient` supports local-first Windows MetaTrader5 and direct MCP HTTP mode. Set `MT5_MCP_URL` (default `http://127.0.0.1:22346/mcp`) and `MT5_MCP_TOKEN`; set `MT5_DATA_MODE=http` to require MCP or `auto` to try the native API first. The client discovers available tools and maps bar, symbol-specification, quote, and account-info tools into the scanner's data contract.

For risk-safe live scans over HTTP MCP, the Headway tool set must also provide today's PnL (directly or through deal history) and current positions plus pending orders. The scanner fails closed when those account risk fields are unavailable.

On the Windows VM, install the project into `.venv`, set the token in the current PowerShell session, then run `scripts/start_astro_desk.ps1`. The launcher probes MT5 MCP and starts the local Streamable HTTP FastMCP server and Signal Hub with `LIVE_TRADING_ENABLED=false`. It reports the $5,000 baseline, $12.50 per-trade risk, $50 daily loss cap, and $250 drawdown kill switch.

Run a complete synthetic two-window rehearsal with `python -m phantom_fund.cli shadow-dry-run`. It scans all six configured symbols, trains a smoke meta-label model, applies the normal strategy/Shield flow, and writes isolated shadow `trades.csv` and `learning.md` files under `fund_state/shadow-dry-run/`.

## Verify

Run the package tests with `pytest -q tests/test_phantom_fund.py`. The repository suite is `pytest -q`. Tests cover strategy construction, DST-aware windows, risk blocks, the seven gates, and MCP shadow execution. MetaTrader5, FastMCP, and broker acceptance are integration checks and require their respective environments.
