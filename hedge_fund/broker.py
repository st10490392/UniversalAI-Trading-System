"""Pilot: a PAPER broker. It has no network or terminal connection and cannot place a real order."""
import json
import os
from dataclasses import asdict
from datetime import datetime, timedelta

from . import journal
from .shield import Account, Proposal, check

MODE = "PAPER"


def load_account(book, state_dir):
    path = state_dir / "account.json"
    if path.exists():
        return Account(**json.loads(path.read_text(encoding="utf-8")))
    start = float(book["account"]["starting_balance"])
    return Account(balance=start, peak=start)


def save_account(account, state_dir):
    state_dir.mkdir(parents=True, exist_ok=True)
    temp = state_dir / "account.json.tmp"
    temp.write_text(json.dumps(asdict(account), indent=1), encoding="utf-8")
    os.replace(temp, state_dir / "account.json")   # a crash cannot leave half a file


def to_dict(p):
    return {**asdict(p), "bar_close": p.bar_close.isoformat()}


def from_dict(d):
    return Proposal(**{**d, "bar_close": datetime.fromisoformat(d["bar_close"])})


def submit(book, state_dir, account, p, now, *, gates_passed):
    """Shield checks the proposal; if allowed it WAITS for the owner's approval."""
    why, lots = check(book, account, p, now, gates_passed=gates_passed, stop_file=(state_dir / "STOP").exists())
    if not why:
        account.pending[p.id] = to_dict(p)
    journal.log(state_dir, "pending" if not why else "blocked", proposal=to_dict(p), reasons=why, lots=lots)
    save_account(account, state_dir)
    return why, lots


def approve(book, state_dir, account, proposal_id, now, *, gates_passed, fill_ratio=1.0):
    """Re-check at approval time, then open on paper. The same id can never open twice."""
    if proposal_id not in account.pending:
        return ["no pending proposal with that id"]
    p = from_dict(account.pending.pop(proposal_id))
    why, lots = check(book, account, p, now, gates_passed=gates_passed, stop_file=(state_dir / "STOP").exists())
    filled = round(int(lots * fill_ratio / book["account"]["lot_step"] + 1e-9) * book["account"]["lot_step"], 8)
    if not why and filled < book["account"]["min_lot"]:
        why = ["nothing filled"]
    if not why:
        account.seen.append(p.id)
        account.trades_today += 1
        account.open.append({**to_dict(p), "lots": filled, "opened": now.isoformat()})
    journal.log(state_dir, "rejected" if why else "paper_open", id=p.id, reasons=why, lots=filled)
    save_account(account, state_dir)
    return why


def settle(book, state_dir, account, bar):
    """Apply one completed bar (bid prices). The stop wins ties and gaps fill at the worse price."""
    point_value = book["account"]["value_per_price_unit_per_lot"]
    spread = bar["spread"]
    for position in list(account.open):
        if bar["time"] < datetime.fromisoformat(position["opened"]):
            continue
        buy = position["side"] == "BUY"
        # A short is closed at the ask.
        shift = 0.0 if buy else spread
        op, hi, lo = bar["open"] + shift, bar["high"] + shift, bar["low"] + shift
        stop, target = position["stop"], position["target"]
        if (lo <= stop) if buy else (hi >= stop):
            price = min(stop, op) if buy else max(stop, op)
        elif (hi >= target) if buy else (lo <= target):
            price = target
        elif bar["time"].hour >= 21 or bar["time"].date() > datetime.fromisoformat(position["opened"]).date():
            price = bar["close"] + shift
        else:
            continue
        sign = 1 if buy else -1
        pnl = sign * (price - position["entry"]) * position["lots"] * point_value
        risk_cash = abs(position["entry"] - position["stop"]) * position["lots"] * point_value
        account.roll_day(bar["time"] + timedelta(minutes=15))
        account.balance += pnl
        account.peak = max(account.peak, account.balance)
        account.consecutive_losses = account.consecutive_losses + 1 if pnl < 0 else 0
        account.open.remove(position)
        journal.record_trade(state_dir, {
            "trade_id": position["id"], "strategy": position["strategy"], "mode": MODE,
            "market": position["symbol"], "side": position["side"], "entry_time": position["opened"],
            "entry_price": position["entry"], "size": position["lots"], "stop": stop, "target": target,
            "exit_time": (bar["time"] + timedelta(minutes=15)).isoformat(), "exit_price": price,
            "pnl": round(pnl, 2), "r_multiple": round(pnl / risk_cash, 3), "notes": position["reason"][:200]})
    save_account(account, state_dir)
