"""Shield: deterministic risk rules. No model can change or skip them."""
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import ROUND_FLOOR, Decimal
from math import isfinite


@dataclass(frozen=True)
class Proposal:
    id: str
    strategy: str
    symbol: str
    side: str              # BUY or SELL
    entry: float
    stop: float
    target: float
    bar_close: datetime    # UTC close of the bar the signal used
    reason: str
    source: str = "rule"   # rule or ai


@dataclass
class Account:
    balance: float
    peak: float
    day: str = ""
    day_start: float = 0.0
    trades_today: int = 0
    consecutive_losses: int = 0
    killed: bool = False
    open: list = field(default_factory=list)
    pending: dict = field(default_factory=dict)
    seen: list = field(default_factory=list)

    def roll_day(self, now):
        day = now.astimezone(timezone.utc).date().isoformat()
        if day > self.day:
            self.day, self.day_start = day, self.balance
            self.trades_today = self.consecutive_losses = 0


def lots_for(book, balance, entry, stop):
    """Round DOWN to the lot step; return 0 if even the minimum lot risks too much."""
    acct = book["account"]
    loss_per_lot = abs(entry - stop) * acct["value_per_price_unit_per_lot"]
    if not (isfinite(loss_per_lot) and loss_per_lot > 0 and balance > 0):
        return 0.0
    budget = balance * book["risk"]["risk_per_trade_pct"] / 100
    step = Decimal(str(acct["lot_step"]))
    lots = (Decimal(str(budget / loss_per_lot)) / step).to_integral_value(ROUND_FLOOR) * step
    lots = min(float(lots), acct["max_lot"])
    return lots if lots >= acct["min_lot"] else 0.0


def news_block(book, now):
    news = book["news"]
    if news["require_calendar"]:
        covered = news["covered_through"]
        if not covered or now.astimezone(timezone.utc).date().isoformat() > covered:
            return "news calendar does not cover today"
    window = timedelta(minutes=news["blackout_minutes"])
    for stamp in news["events_utc"]:
        event = datetime.fromisoformat(stamp)
        if event.tzinfo is None:
            return "calendar event has no timezone"
        if abs(now - event) <= window:
            return f"news blackout around {stamp}"
    return None


def check(book, account, p, now, *, gates_passed, stop_file=False):
    """Return (reasons_to_block, lots). Empty reasons means allowed."""
    risk = book["risk"]
    if now.tzinfo is None or p.bar_close.tzinfo is None:
        return ["timestamps must carry a timezone"], 0.0
    account.roll_day(now)
    why = []
    if stop_file:
        why.append("STOP file present")
    drawdown = (account.peak - account.balance) / account.peak * 100
    if drawdown >= risk["kill_switch_drawdown_pct"]:
        account.killed = True
    if account.killed:
        why.append("kill switch is on")
    if p.symbol != book["mandate"]["symbol"]:
        why.append("symbol is outside the mandate")
    if p.id in account.seen:
        why.append("duplicate proposal")
    prices = (p.entry, p.stop, p.target)
    if p.side not in ("BUY", "SELL") or not all(isfinite(v) and v > 0 for v in prices):
        return why + ["invalid side or prices"], 0.0
    sign = 1 if p.side == "BUY" else -1
    if not (sign * (p.entry - p.stop) > 0 and sign * (p.target - p.entry) > 0):
        why.append("stop or target is on the wrong side")
    elif abs(p.target - p.entry) / abs(p.entry - p.stop) < risk["min_reward_risk"] - 1e-9:
        why.append("reward to risk is too low")
    age = (now - p.bar_close).total_seconds() / 60
    if not 0 <= age <= risk["max_data_age_minutes"]:
        why.append(f"stale or future price data ({age:.1f} minutes)")
    if len(account.open) >= risk["max_open_positions"]:
        why.append("a position is already open")
    if account.trades_today >= risk["max_trades_per_day"]:
        why.append("daily trade limit reached")
    if account.consecutive_losses >= risk["max_consecutive_losses"]:
        why.append("too many losses in a row today")
    lots = lots_for(book, account.balance, p.entry, p.stop)
    if lots <= 0:
        why.append("minimum lot would exceed the risk budget")
    # The new trade's own stop-out must not carry the day through its loss limit.
    start = account.day_start or account.balance
    at_stop = account.balance - lots * abs(p.entry - p.stop) * book["account"]["value_per_price_unit_per_lot"]
    if (start - at_stop) / start * 100 >= risk["daily_loss_limit_pct"]:
        why.append("daily loss limit")
    blocked = news_block(book, now)
    if blocked:
        why.append(blocked)
    if risk["require_gates_passed"] and not gates_passed:
        why.append("strategy has not passed all 7 gates")
    return why, lots if not why else 0.0
