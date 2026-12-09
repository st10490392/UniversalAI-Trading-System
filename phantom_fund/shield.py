"""Deterministic execution and account risk controls. Never accepts LLM overrides."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping
from zoneinfo import ZoneInfo
import tomllib
import math
from decimal import Decimal, ROUND_DOWN
from types import MappingProxyType

SAST = ZoneInfo("Africa/Johannesburg")
NY = ZoneInfo("America/New_York")
SYMBOL_ALIASES = {"NASDAQ-100": "NAS100", "DJ30": "US30", "US500": "SPX500"}


def canonical_symbol(symbol: str) -> str:
    normalized = str(symbol).strip().upper()
    return SYMBOL_ALIASES.get(normalized, normalized)


@dataclass(frozen=True)
class AccountProfile:
    account_id: str = "default"
    balance: float = 5000.0
    currency: str = "USD"
    account_login: int | None = None
    server: str | None = None
    expected_server: str | None = None
    account_type: str | None = None
    leverage: int | None = None
    risk_fraction: float = 0.0025
    daily_loss_fraction: float = 0.01
    max_drawdown_fraction: float = 0.05
    max_risk_per_trade: float | None = None
    daily_loss_limit: float | None = None
    operator_equity_floor_date: str | None = None
    operator_equity_floor: float | None = None
    broker_timezone: str | None = None
    strategy_ids: tuple[str, ...] = ()
    max_drawdown_loss: float | None = None
    allowed_symbols: tuple[str, ...] = ("EURUSD", "GBPUSD", "XAUUSD", "NAS100", "US30", "SPX500")
    max_positions: int = 1
    max_trades_per_window: int = 1
    active: bool = True
    live_trading_enabled: bool = False
    mode: str = "shadow"
    max_spread_risk_fraction: float = 0.10

    def __post_init__(self):
        if self.account_id == "deriv_synthetic_demo" and (
                self.expected_server != "Deriv-Demo" or self.account_type != "demo" or
                self.mode != "shadow" or self.live_trading_enabled is not False):
            raise ValueError("Deriv synthetic account must be pinned to Deriv-Demo in shadow mode")

    def allows(self, symbol: str) -> bool:
        permitted = {canonical_symbol(item) for item in self.allowed_symbols}
        return canonical_symbol(symbol) in permitted

    @classmethod
    def from_toml(cls, path: str | Path, account_id: str = "default"):
        data = tomllib.loads(Path(path).read_text(encoding="utf-8"))
        values = data.get("accounts", {}).get(account_id)
        if not values:
            raise KeyError(f"account not configured: {account_id}")
        values = dict(values)
        if "allowed_symbols" in values:
            values["allowed_symbols"] = tuple(values["allowed_symbols"])
        if "strategy_ids" in values:
            values["strategy_ids"] = tuple(values["strategy_ids"])
        values["broker_timezone"] = values.get("broker_timezone") or None
        return cls(account_id=account_id, **values)


class AccountRegistry:
    """Immutable collection of named profiles; every lookup gets isolated policy."""

    def __init__(self, profiles: Mapping[str, AccountProfile]):
        if not profiles:
            raise ValueError("at least one account profile is required")
        self._profiles = MappingProxyType(dict(profiles))

    @classmethod
    def from_toml(cls, path: str | Path) -> "AccountRegistry":
        data = tomllib.loads(Path(path).read_text(encoding="utf-8"))
        profiles = {name: AccountProfile.from_toml(path, name)
                    for name in data.get("accounts", {})}
        return cls(profiles)

    def profile(self, account_id: str) -> AccountProfile:
        try:
            return self._profiles[account_id]
        except KeyError as exc:
            raise KeyError(f"account not configured: {account_id}") from exc

    def shield(self, account_id: str) -> "Shield":
        return Shield(self.profile(account_id))

    @property
    def profiles(self) -> Mapping[str, AccountProfile]:
        return self._profiles

    @property
    def all_allowed_symbols(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(canonical_symbol(symbol)
                                  for profile in self._profiles.values()
                                  for symbol in profile.allowed_symbols))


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
    if moment.tzinfo is None or moment.utcoffset() is None or moment.astimezone(SAST).weekday() >= 5:
        return None
    if in_london_window(moment):
        return "london"
    if in_nyse_window(moment):
        return "nyse"
    return None


def news_blocked(moment: datetime, events: Iterable[NewsEvent], before: int = 30, after: int = 15,
                 currencies: Iterable[str] = ("USD", "EUR", "GBP")) -> bool:
    now = moment.astimezone(ZoneInfo("UTC"))
    currencies = {currency.upper() for currency in currencies}
    return any(e.currency.upper() in currencies and e.impact.lower() == "high" and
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
                      volume_max: float | None = None, risk_budget: float | None = None) -> float:
    if min(balance, risk_fraction, tick_size, tick_value, volume_min, volume_step) <= 0 or entry == stop:
        return 0.0
    risk_cash = min(Decimal(str(balance)) * Decimal(str(risk_fraction)), Decimal(str(risk_budget))) \
        if risk_budget is not None else Decimal(str(balance)) * Decimal(str(risk_fraction))
    if risk_cash <= 0:
        return 0.0
    price_distance = abs(Decimal(str(entry)) - Decimal(str(stop)))
    cash_per_lot = price_distance / Decimal(str(tick_size)) * Decimal(str(tick_value))
    raw = risk_cash / cash_per_lot
    if volume_max is not None:
        raw = min(raw, Decimal(str(volume_max)))
    step = Decimal(str(volume_step))
    lots = (raw / step).to_integral_value(rounding=ROUND_DOWN) * step
    if lots < Decimal(str(volume_min)):
        return 0.0
    return round(float(lots), 8)


class Shield:
    """Pure policy checks; callers cannot replace the account limits with rationale."""
    def __init__(self, profile: AccountProfile | None = None):
        self.profile = profile or AccountProfile()

    def operator_floor_remaining(self, now: datetime, equity: float | None) -> float | None:
        p = self.profile
        if p.operator_equity_floor_date is None and p.operator_equity_floor is None:
            return None
        try:
            floor_date = date.fromisoformat(p.operator_equity_floor_date)
            floor = Decimal(str(p.operator_equity_floor))
            if not floor.is_finite() or floor <= 0:
                raise ValueError
        except (TypeError, ValueError, ArithmeticError):
            return 0.0
        if now.astimezone(SAST).date() != floor_date:
            return None
        if equity is None or not isinstance(equity, (int, float)) or not math.isfinite(equity) or equity <= 0:
            return 0.0
        return float(max(Decimal('0'), Decimal(str(equity)) - floor))

    def evaluate(self, *, now: datetime, entry: float, stop: float, take_profit: float,
                 tick_size: float, tick_value: float, volume_min: float, volume_step: float,
                 open_positions: int = 0, trades_this_window: int = 0, daily_pnl: Any = 0.0,
                 pnl_source: str | None = None, pnl_complete: bool = False,
                 equity: float | None = None, peak_equity: float | None = None,
                 events: Iterable[NewsEvent] = (), active: bool = True, live_enabled: bool = False,
                 side: str | None = None, symbol: str | None = None,
                 spread: float | None = None, volume_max: float | None = None) -> RiskDecision:
        p = self.profile
        if now.tzinfo is None or now.utcoffset() is None:
            return RiskDecision(False, "timezone_aware_time_required")
        pnl_complete = pnl_source == "mt5_history_deals" and pnl_complete is True
        positive = (entry, stop, take_profit, tick_size, tick_value, volume_min, volume_step,
                    p.balance, p.risk_fraction, p.daily_loss_fraction, p.max_drawdown_fraction,
                    p.max_spread_risk_fraction)
        optional_positive = (equity, peak_equity, volume_max, p.max_risk_per_trade, p.daily_loss_limit, p.max_drawdown_loss)
        counts = (open_positions, trades_this_window, p.max_positions, p.max_trades_per_window)
        if (any(not isinstance(value, (int, float)) or isinstance(value, bool) or
                not math.isfinite(value) or value <= 0 for value in positive) or
            any(value is not None and (not isinstance(value, (int, float)) or isinstance(value, bool) or
                not math.isfinite(value) or value <= 0) for value in optional_positive) or
            any(not isinstance(value, int) or isinstance(value, bool) or value < 0 for value in counts) or
            (daily_pnl is not None and (not isinstance(daily_pnl, (int, float)) or
                                        isinstance(daily_pnl, bool) or not math.isfinite(daily_pnl))) or
            p.risk_fraction > 1 or p.max_positions < 1 or p.max_trades_per_window < 1):
            return RiskDecision(False, "invalid_risk_inputs")
        if side not in (None, "long", "short"):
            return RiskDecision(False, "invalid_side")
        if spread is not None:
            if not isinstance(spread, (int, float)) or not math.isfinite(spread) or spread < 0:
                return RiskDecision(False, "invalid_spread")
            if spread > abs(entry - stop) * p.max_spread_risk_fraction:
                return RiskDecision(False, "spread_exceeds_risk_limit")
        if not p.active:
            return RiskDecision(False, "account_disabled")
        if live_enabled and not p.live_trading_enabled:
            return RiskDecision(False, "account_live_disabled")
        if daily_pnl is None:
            return RiskDecision(False, "daily_pnl_unavailable")
        if live_enabled and not pnl_complete:
            return RiskDecision(False, "daily_pnl_unavailable")
        if symbol is not None and not p.allows(symbol):
            return RiskDecision(False, "symbol_not_allowed")
        if not active:
            return RiskDecision(False, "outside_allowed_session")
        if open_positions >= p.max_positions:
            return RiskDecision(False, "position_limit")
        if trades_this_window >= p.max_trades_per_window:
            return RiskDecision(False, "session_trade_limit")
        daily_limit = p.daily_loss_limit if p.daily_loss_limit is not None else p.balance * p.daily_loss_fraction
        if daily_pnl <= -daily_limit:
            return RiskDecision(False, "daily_loss_limit")
        drawdown_limit = p.max_drawdown_loss if p.max_drawdown_loss is not None else p.balance * p.max_drawdown_fraction
        drawdown_reference = max(p.balance, peak_equity if peak_equity is not None else p.balance)
        current_equity = equity if equity is not None else p.balance
        drawdown_remaining = drawdown_limit - max(0.0, drawdown_reference - current_equity)
        if drawdown_remaining <= 0:
            return RiskDecision(False, "drawdown_kill_switch")
        operator_remaining = self.operator_floor_remaining(now, equity)
        if operator_remaining is not None and operator_remaining <= 0:
            return RiskDecision(False, "operator_daily_equity_unavailable" if equity is None else "operator_daily_equity_floor")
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
        risk_budget = min(daily_limit + daily_pnl, drawdown_remaining)
        if operator_remaining is not None:
            risk_budget = min(risk_budget, operator_remaining)
        if p.max_risk_per_trade is not None:
            risk_budget = min(risk_budget, p.max_risk_per_trade)
        lot = lot_size_for_risk(min(p.balance, current_equity), p.risk_fraction, entry, stop, tick_size, tick_value,
                                volume_min, volume_step, volume_max=volume_max, risk_budget=risk_budget)
        if lot <= 0:
            return RiskDecision(False, "minimum_volume_exceeds_risk_budget")
        # live_enabled is intentionally informational here; execution layer owns that gate.
        return RiskDecision(True, "approved" if live_enabled else "approved_shadow", lot)
