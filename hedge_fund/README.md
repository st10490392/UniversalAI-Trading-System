# Mini hedge fund (paper only)

A separate, paper-only desk built on this repository's data and backtester. It has **no live order code**
and does not change `brain.py` or the EA.

| Role | File | Job | AI? |
| --- | --- | --- | --- |
| Scout | `strategies.py` | Exact entry rules with a written hypothesis | No |
| Lab | `lab.py` | 7 gates with walk-forward testing | No |
| Shield | `shield.py` | Size, stops, daily limit, loss streak, kill switch, news, stale data, duplicates | No |
| Pilot | `broker.py` | Paper fills, only after your approval | No |
| Journal | `journal.py` | `trades.csv` and `decisions.jsonl` | No |
| Coordinator | `agent.py` | Investigates with read-only tools, proposes or stands down | Yes |

## Use

Python 3.11 or newer, from the repository root:

```powershell
python -m hedge_fund research   # run the 7 gates; saves the verdicts
python -m hedge_fund scan       # check the latest bar for rule signals
python -m hedge_fund ask        # let the AI look and decide (needs GROQ_API_KEY in .env)
python -m hedge_fund approve ID # open a waiting proposal on paper
python -m hedge_fund settle     # apply newer bars to open paper positions
python -m hedge_fund brief      # balance, positions, verdicts, last decisions
```

Settings are in `playbook.toml`. State is written to `hedge_fund_state/` (not committed).
Create a file named `STOP` in that folder to block all new entries.

Every proposal is blocked until you fill in the news calendar (`covered_through`, `events_utc`) and its
rule has passed all 7 gates. Proposals also expire 5 minutes after the signal bar closes.
The AI's own calls have no backtest, so they are logged but never opened while `require_gates_passed`
is on. That log is the start of a forward test.

## First research result (XAUUSD M15, 2022-08-30 to 2026-11-25)

No rule passed. 13 walk-forward windows, 42 variants, 0.5% risk per trade.

| Rule | Test trades | Average per trade | At 2x costs | Failed gates |
| --- | --- | --- | --- | --- |
| ny_breakout | 589 | +0.011R | -0.030R | costs, robustness, luck, baseline |
| london_breakout | 371 | -0.051R | -0.102R | costs, out of sample, robustness, luck, baseline |
| sweep_reclaim | 737 | -0.134R | -0.186R | costs, out of sample, robustness, luck, baseline |

The frozen NY rule (lookback 4, ATR ratio 1.05, 3R) over the whole file had profit factor about 1.04
(2022: 1.08, 2023: 0.91, 2024: 1.09, 2025: 1.22, 2026: 0.92). `audit_xau_folds.py` reports higher figures,
but covers only later stretches of each file and uses different costs and session filters.

## How to read the gates

- Gate 1 only checks that a hypothesis is written. It cannot check that it is true.
- Gate 4 checks nearby settings and bull, bear and chop periods, but not other symbols yet.
- Gate 6 compares return divided by drawdown against buy-and-hold, and average R against random entries.
- Parameters are chosen on training months only, but the rule ideas were written with this history already
  known, so even the test windows are not fully unseen.
- The 2025-11 to 2026-11 export has no tick value, so the older file's value is assumed.

## Not built yet

- No live price feed. Data comes from CSV files (`--csv` accepts others).
- No 24/7 server, schedule, Telegram or Discord messages.
- No broker connection, and no automatic news calendar.
- Paper entries use the signal bar's close as an estimate. `settle` ignores the bar already in progress at
  approval, checks losses only when run, and models partial fills only in tests.
- No regime filter, drift alarm or weekly review.
