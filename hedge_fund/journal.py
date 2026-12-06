"""Journal: every closed paper trade, plus every decision with its reason."""
import csv
import json
from datetime import datetime, timezone

COLUMNS = ("trade_id,strategy,mode,market,side,entry_time,entry_price,size,stop,target,exit_time,exit_price,"
           "fees,funding,slippage,pnl,r_multiple,setup_score,regime,backtest_id,backtest_expected_r,notes").split(",")


def record_trade(state_dir, row):
    """Unknown columns stay blank. Numbers are never guessed."""
    if unknown := set(row) - set(COLUMNS):
        raise ValueError(f"unknown journal columns: {sorted(unknown)}")
    state_dir.mkdir(parents=True, exist_ok=True)
    path = state_dir / "trades.csv"
    new = not path.exists()
    with path.open("a", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, COLUMNS, restval="")
        if new:
            writer.writeheader()
        writer.writerow(row)


def log(state_dir, kind, **details):
    state_dir.mkdir(parents=True, exist_ok=True)
    entry = {"at": datetime.now(timezone.utc).isoformat(), "kind": kind, **details}
    with (state_dir / "decisions.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, default=str) + "\n")


def recent(state_dir, name="decisions.jsonl", count=10):
    path = state_dir / name
    return path.read_text(encoding="utf-8").splitlines()[-count:] if path.exists() else []
