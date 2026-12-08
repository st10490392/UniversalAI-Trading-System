"""Deterministic execution and account risk controls. Never accepts LLM overrides."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Iterable, Mapping
from zoneinfo import ZoneInfo
import tomllib

SAST = ZoneInfo("Africa/Johannesburg")
NY = ZoneInfo("America/New_York")


@dataclass(frozen=True)
class AccountProfile:
    account_id: str = "default"
    balance: float = 5000.0
    risk_fraction: float = 0.0025
    daily_loss_fraction: float = 0.01
    max_drawdown_fraction: float = 0.05
    max_positions: int = 1
    max_trades_per_window: int = 1

    @classmethod
    def from_toml(cls, path: str | Path, account_id: str = "default"):
        data = tomllib.loads(Path(path).read_text(encoding="utf-8"))
        values = data.get("accounts", {}).get(account_id)
        if not values:
            raise KeyError(f"account not configured: {account_id}")
        return cls(account_id=account_id, **values)


@dataclass(frozen=True)
class NewsEvent:
    name: str
    time: datetime
    currency: str = "USD"
    impact: str = "high"


@dataclass(frozen=True)
class RiskDecision:
    allowed: bool
    reason: str
    lot_size: float = 0.0


def in_london_window(moment: datetime) -> bool:
    local = moment.astimezone(SAST)
    return time(9, 45) <= local.time().replace(tzinfo=None) < time(12)


def in_nyse_window(moment: datetime) -> bool:
    local = moment.astimezone(NY)
    return time(9, 30) <= local.time().replace(tzinfo=None) < time(11)


def active_window(moment: datetime) -> str | None:
    if in_london_window(moment):
        return "london"
    if in_nyse_window(moment):
        return "nyse"
    return None


def news_blocked(moment: datetime, events: Iterable[NewsEvent], before: int = 30, after: int = 15) -> bool:
    now = moment.astimezone(ZoneInfo("UTC"))
    return any(e.currency == "USD" and e.impact.lower() == "high" and
               e.time.astimezone(ZoneInfo("UTC")) - timedelta(minutes=before) <= now <=
               e.time.astimezone(ZoneInfo("UTC")) + timedelta(minutes=after) for e in events)


def load_calendar(path: str | Path) -> list[NewsEvent]:
    data = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    events = []
    for item in data.get("events", []):
        if "time" in item:
            when = datetime.fromisoformat(item["time"])
        else:
            zone = ZoneInfo(item.get("timezone", "UTC"))
            when = datetime.combine(date.fromisoformat(item["date"]), time.fromisoformat(item["local_time"]), zone)
        if when.tzinfo is None or when.utcoffset() is None:
            raise ValueError(f"news event must be timezone-aware: {item.get('name')}")
        events.append(NewsEvent(item["name"], when, item.get("currency", "USD"), item.get("impact", "high")))
    # NFP has a recurring first-Friday pattern. The dated calendar below also
    # carries BLS exceptions (for example holiday shifts) and exact release times.
    year = datetime.now(timezone.utc).year
    for recurring in data.get("recurring", []):
        if recurring.get("rule") != "first_friday":
            continue
        zone = ZoneInfo(recurring.get("timezone", "Africa/Johannesburg"))
        at = time.fromisoformat(recurring.get("local_time", "15:30"))
        for y in (year, year + 1):
            for month in range(1, 13):
                first = date(y, month, 1)
                first_friday = first.replace(day=1 + (4 - first.weekday()) % 7)
                events.append(NewsEvent(recurring["name"], datetime.combine(first_friday, at, zone),
                                        recurring.get("currency", "USD"), recurring.get("impact", "high")))
    return events


def lot_size_for_risk(balance: float, risk_fraction: float, entry: float, stop: float,
                      tick_size: float, tick_value: float, volume_min: float, volume_step: float,
                      volume_max: float | None = None) -> float:
    if min(balance, risk_fraction, tick_size, tick_value, volume_min, volume_step) <= 0 or entry == stop:
        return 0.0
    risk_cash = balance * risk_fraction
    cash_per_lot = abs(entry - stop) / tick_size * tick_value
    raw = risk_cash / cash_per_lot
    lots = (raw // volume_step) * volume_step
    if lots < volume_min:
        return 0.0
    if volume_max is not None:
        lots = min(lots, volume_max)
    return round(lots, 8)


class Shield:
    """Pure policy checks; callers cannot replace the account limits with rationale."""
    def __init__(self, profile: AccountProfile | None = None):
        self.profile = profile or AccountProfile()

    def evaluate(self, *, now: datetime, entry: float, stop: float, take_profit: float,
                 tick_size: float, tick_value: float, volume_min: float, volume_step: float,
                 open_positions: int = 0, trades_this_window: int = 0, daily_pnl: float = 0.0,
                 equity: float | None = None, peak_equity: float | None = None,
                 events: Iterable[NewsEvent] = (), active: bool = True, live_enabled: bool = False,
                 side: str | None = None) -> RiskDecision:
        p = self.profile
        if now.tzinfo is None or now.utcoffset() is None:
            return RiskDecision(False, "timezone_aware_time_required")
        if not active:
            return RiskDecision(False, "outside_allowed_session")
        if open_positions >= p.max_positions:
            return RiskDecision(False, "position_limit")
        if trades_this_window >= p.max_trades_per_window:
            return RiskDecision(False, "session_trade_limit")
        if daily_pnl <= -p.balance * p.daily_loss_fraction:
            return RiskDecision(False, "daily_loss_limit")
        if equity is not None and peak_equity is not None and peak_equity - equity >= p.balance * p.max_drawdown_fraction:
            return RiskDecision(False, "drawdown_kill_switch")
        if news_blocked(now, events):
            return RiskDecision(False, "high_impact_news_blackout")
        risk = abs(entry - stop)
        reward = take_profit - entry if take_profit > entry else entry - take_profit
        if risk <= 0 or abs(reward - 2 * risk) > max(1e-9, tick_size * 0.5):
            return RiskDecision(False, "invalid_or_non_2R_bracket")
        if side == "long" and not (stop < entry < take_profit):
            return RiskDecision(False, "invalid_long_bracket")
        if side == "short" and not (take_profit < entry < stop):
            return RiskDecision(False, "invalid_short_bracket")
        lot = lot_size_for_risk(p.balance, p.risk_fraction, entry, stop, tick_size, tick_value, volume_min, volume_step)
        if lot <= 0:
            return RiskDecision(False, "minimum_volume_exceeds_risk_budget")
        # live_enabled is intentionally informational here; execution layer owns that gate.
        return RiskDecision(True, "approved" if live_enabled else "approved_shadow", lot)
