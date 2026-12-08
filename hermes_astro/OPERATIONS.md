# Six-role Phantom Fund operating desk

These roles share deterministic Fund services. They are not six autonomous processes with permission to trade independently.

| Role | Implementation | Operational boundary |
| --- | --- | --- |
| Coordinator | `phantom-smc-coordinator` Hermes skill | Discovers deployed capabilities and validates identity/policy before delegation. |
| Scout | Weekday London/NYSE cron jobs, `FundService` scans | News context never overrides the deterministic blackout. Only returned 8.0+ Shield-approved setups qualify. |
| Lab | `phantom_fund.quant.nightly_lab` | Real exports and audited labels only; 2x costs and chronological walk-forward evaluation. No labels means no model retraining. |
| Pilot + Multi-Account Signal Hub | `mcp_server.py`, `hub_api.py`, `ASTRO_Signal_Receiver.mq5` | Master live execution is Headway-bound. Secondary directives are account-bound, expiring, and locally sized. Funded account stays execution-disabled. |
| Shield | `AccountRegistry`, per-profile `Shield`, receiver-local checks | Accounts do not share equity, positions, loss limits, or permission to execute. |
| Journal | Audit cron jobs, `log_session_review`, `fund_state/learning.md` | Actual fills and PnL only. Order acceptance and client acknowledgements do not prove a fill. |

## Account policy

| Profile | Baseline | Risk/trade | Daily stop | Drawdown stop | Symbols | Live |
| --- | ---: | ---: | ---: | ---: | --- | --- |
| headway_contest, login 201145482 | $60.31 | at most $5 | $30 | $45 | EURUSD, GBPUSD | Profile enabled; runtime flag and verified MT5 connection also required |
| funded_5k | $5,000 | 0.25% of own equity, at most $12.50 | $50 | $250 | EURUSD, GBPUSD, XAUUSD, NASDAQ-100, DJ30, US500 | Disabled; hub/shadow only |

Each receiver requires its own account identity, token, broker symbol mapping, equity, contract values, spread checks and local loss/trade limits. No master lot size is transmitted. MQL5 EAs execute on desktop/VPS MT5, not the mobile application. Mobile access may view a secured hub; it does not turn the mobile app into an EA host.

## Recurring weekdays, Africa/Johannesburg

All jobs attach `phantom-smc-coordinator` and use this worktree. The existing seven NYSE job IDs are retained, rather than creating overlapping execution jobs.

| Purpose | Local times | Cron expressions |
| --- | --- | --- |
| Scout London, eligible execution | 09:45, then every 15m 10:00–11:45 | `45 9 * * 1-5`; `*/15 10-11 * * 1-5` |
| Scout London, scan-only | 12:00 | `0 12 * * 1-5` |
| Journal London | 12:05 | `5 12 * * 1-5` |
| Scout NYSE, eligible execution | Every 15m 16:30–18:00 | `30 16 * * 1-5`; `45 16 * * 1-5`; `0 17 * * 1-5`; `15 17 * * 1-5`; `30 17 * * 1-5`; `45 17 * * 1-5`; `0 18 * * 1-5` |
| Journal NYSE | 18:05 | `5 18 * * 1-5` |
| Lab | 20:30 | `30 20 * * 1-5` |

The session gate still follows exchange time/DST. An 18:00 check at the end of the allowed window may correctly return no setup; scheduling is not permission to bypass that gate. Execution jobs skip missed runs rather than execute delayed stale signals. London audit delivers only if actual trades occurred. NYSE audit delivers actual end-of-day PnL, explicitly noting unavailable data. Telegram delivery uses the existing verified job origin; no new chat credentials are introduced.

## No-restart rollout, December 8, 2026

The existing live MCP service is deliberately retained for today's 16:30–18:00 SAST checks and 18:05 audit. It exposes four legacy tools and reports Headway login 201145482, $60.31 balance/equity, zero positions, Forex-only allowlist, live enabled, and $5/$30/$45 caps at verification time.

The source upgrade is not automatically loaded into that process. Scheduled prompts discover tools; an unavailable secondary-account scan is reported as unavailable and does not prevent independent Headway checks. The legacy status lacks `account_active`; jobs additionally verify the exact local Headway profile is active, while still requiring all live identity and Shield caps from runtime. No service restart or trade is needed to validate source/tests.

Activating the new multi-account MCP/hub requires a separately planned service rollout outside the protected session. Run `uvicorn phantom_fund.hub_api:app --host 127.0.0.1 --port 8000 --workers 1` with the project environment, and connect administrative MCP clients to `/mcp/` using a distinct `HUB_MCP_TOKEN`; receiver tokens `HUB_TOKEN_<account_id>` do not grant MCP administration. A separate stdio server or multiple workers would have independent directive caches and must not be used for broadcasting. The combined-app integration test exercises an MCP scan followed by receiver polling in one process. Primary-account execution belongs exclusively to MCP; primary hub directives are non-executable. Secondary receivers must atomically claim `/v1/claim` before sending, then report `submitted` or `rejected` via `/v1/ack`. Account/signal receipt reservations persist in `fund_state/directive_receipts.sqlite3` across rescans/restarts and are never automatically released after ambiguous submissions. Receiver receipts do not independently verify fills. A source test pass alone is not evidence of a deployed hub, receiver polling, or order fill. Secrets stay outside version control. Keep private hub endpoints loopback unless protected by authenticated TLS/private networking.

Later read-back during final verification showed the live endpoint exposing five tools (including account scanning), balance/equity $41.31, daily PnL $0, drawdown $19, zero positions and unchanged $5/$30/$45 caps. The $60.31 value remains the configured baseline, not current balance. No restart or order was performed by this task; the cause of the externally observed runtime/account change is unverified. The endpoint's five-tool inventory still does not establish deployment of this final six-tool source or authenticated combined hub.

## Lab data contract

Run with the project environment:

    .venv/Scripts/python.exe -m phantom_fund.quant.nightly_lab --state-dir fund_state --data-dir fund_state/exports --labeled-setups fund_state/labeled_setups.csv

The audited CSV supplies setup_id/setup_at/outcome_at/candidate/role/win/realized_r/cost_r plus supported pre-outcome model features. Timestamps must be timezone-aware and outcomes must not precede setup or lie in the future. Comparison rows require matching parent_candidate. Duplicate identities, invalid costs, and leakage-prone feature fields are rejected or excluded.

When supplied labels are absent, `quant/replay.py` builds `replayed_setups.csv` from actual exported closed bars and existing LSDF detection. It restricts HTF/peer data to information available at setup close, uses stable timestamped identities, resolves ambiguous bars stop-first, gives no fill-bar target credit, and censors unresolved outcomes rather than inventing losses. These are explicitly historical simulations, not actual fills. Costs currently disclose an export-time spread snapshot proxy and unmeasured zero commission/slippage assumptions; they are not historical all-in costs. Replay uses M5, a 12-bar pending TTL and 48-bar outcome horizon and does not claim live session/news/Shield parity.

Replay does not fabricate baseline/neighbor comparisons; without real comparisons its seven-gate approval fails and the prior model is preserved. This deployment has no supplied `fund_state/labeled_setups.csv`; no production model retraining is claimed. The fixture integration has exercised an actual LSDF-derived simulated stop outcome and correctly withheld model promotion. Chronological return folds alone are not proof of out-of-sample model validation; reports explicitly retain `model_oos_validated=false`.

Use `hermes cron` or `cronjob_manage` for scheduler changes. The YAML config snippet only defines MCP connections; jobs are stored by Hermes's scheduler, not an invented YAML `cron` list.
