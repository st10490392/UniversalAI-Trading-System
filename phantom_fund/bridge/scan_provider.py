"""Build approved scan candidates from terminal history, without submitting orders."""
from __future__ import annotations
import os
import math
from datetime import datetime, time, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..quant.exporter import MT5Exporter
from ..time_utils import parse_timestamp
from .mt5_mcp_client import MT5MCPClient
from ..strategy.lsdf_engine import Candle, detect_setups, equal_level_pools, previous_day_pools, tracked_session_pools
from ..shield import active_window


def broker_day_bounds(now: datetime, timezone_name: str | None) -> tuple[datetime, datetime]:
    """Return the current broker-local day as UTC-aware MT5 query bounds."""
    if now.tzinfo is None or now.utcoffset() is None or not timezone_name:
        raise ValueError("broker timezone and timezone-aware current time are required")
    try:
        zone = ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError("configured broker timezone is invalid") from exc
    broker_now = now.astimezone(zone)
    start = datetime.combine(broker_now.date(), time.min, tzinfo=zone)
    return start.astimezone(timezone.utc), now.astimezone(timezone.utc)


def deals_in_broker_day(deals: Any, start: datetime, end: datetime) -> list[Any] | None:
    """Validate and filter broker history by UTC bounds; unknown timestamps fail closed."""
    if (deals is None or start.tzinfo is None or start.utcoffset() is None or
            end.tzinfo is None or end.utcoffset() is None or
            start.astimezone(timezone.utc) >= end.astimezone(timezone.utc)):
        return None
    filtered = []
    for deal in deals:
        get = deal.get if isinstance(deal, dict) else lambda key, default=None: getattr(deal, key, default)
        stamp = get("time", None)
        try:
            stamp_utc = parse_timestamp(stamp, allow_epoch=True)
        except ValueError:
            return None
        if start <= stamp_utc < end:
            filtered.append(deal)
    return filtered


def realized_pnl_from_deals(deals, mt5=None) -> float | None:
    """Sum MT5 trade/fee deals; omit deposits, credits and bonuses."""
    if deals is None:
        return None
    excluded_names = {"balance", "credit", "bonus", "buy_canceled", "sell_canceled",
                      "dividend", "dividend_franked"}
    excluded_values = {2, 3, 6, 13, 14, 15, 16}
    allowed_values = {0, 1, 4, 5, 7, 8, 9, 10, 11, 12, 17}
    total = 0.0
    for deal in deals:
        get = deal.get if isinstance(deal, dict) else lambda key, default=None: getattr(deal, key, default)
        deal_type = get("type", get("deal_type", None))
        if isinstance(deal_type, str):
            name = deal_type.rsplit(".", 1)[-1].lower().removeprefix("deal_type_")
            if name in excluded_names:
                continue
            allowed_names = {"buy", "sell", "charge", "correction", "commission", "commission_daily",
                             "commission_monthly", "commission_agent_daily", "commission_agent_monthly",
                             "interest", "tax"}
            if name not in allowed_names:
                return None
        elif isinstance(deal_type, (int, float)) and not isinstance(deal_type, bool):
            if not math.isfinite(float(deal_type)) or int(deal_type) != deal_type:
                return None
            if mt5 is not None:
                excluded_values = {int(getattr(mt5, name)) for name in
                    ("DEAL_TYPE_BALANCE", "DEAL_TYPE_CREDIT", "DEAL_TYPE_BONUS", "DEAL_TYPE_BUY_CANCELED",
                     "DEAL_TYPE_SELL_CANCELED", "DEAL_TYPE_DIVIDEND", "DEAL_TYPE_DIVIDEND_FRANKED")
                    if hasattr(mt5, name)} | excluded_values
                allowed_values.update(int(getattr(mt5, name)) for name in
                    ("DEAL_TYPE_BUY", "DEAL_TYPE_SELL", "DEAL_TYPE_CHARGE", "DEAL_TYPE_CORRECTION",
                     "DEAL_TYPE_COMMISSION", "DEAL_TYPE_COMMISSION_DAILY", "DEAL_TYPE_COMMISSION_MONTHLY",
                     "DEAL_TYPE_COMMISSION_AGENT_DAILY", "DEAL_TYPE_COMMISSION_AGENT_MONTHLY",
                     "DEAL_TYPE_INTEREST", "DEAL_TYPE_TAX") if hasattr(mt5, name))
            if int(deal_type) in excluded_values:
                continue
            if int(deal_type) not in allowed_values:
                return None
        else:
            return None
        values = []
        for key in ("profit", "commission", "swap", "fee"):
            try:
                value = float(get(key, 0) or 0)
            except (TypeError, ValueError, OverflowError):
                return None
            if not math.isfinite(value):
                return None
            values.append(value)
        total += sum(values)
        if not math.isfinite(total):
            return None
    return total

class MT5ScanProvider:
    def __init__(self, *, exporter: MT5Exporter | None = None, broker_suffix: str = "", bars_per_timeframe: int = 1200,
                 baseline_equity: float = 5000.0, allowed_symbols: tuple[str, ...] | None = None,
                 broker_timezone: str | None = None):
        self.exporter = exporter or MT5Exporter(mcp_client=MT5MCPClient.from_env())
        self.broker_suffix, self.bars_per_timeframe = broker_suffix, bars_per_timeframe
        self.baseline_equity = baseline_equity
        self.allowed_symbols = tuple(allowed_symbols) if allowed_symbols is not None else None
        self.broker_timezone = broker_timezone or None

    @staticmethod
    def _candles(rows: list[dict[str, Any]]) -> list[Candle]:
        result = []
        for row in rows:
            try:
                stamp = parse_timestamp(row.get("time"), allow_epoch=True)
            except ValueError:
                continue
            result.append(Candle(stamp, float(row["open"]), float(row["high"]), float(row["low"]), float(row["close"]), float(row.get("tick_volume", 0))))
        # The last terminal bar is usually still forming, so never trade from it.
        return result[:-1]

    @staticmethod
    def _weekly(daily: list[Candle]) -> list[Candle]:
        weeks: dict[tuple[int, int], list[Candle]] = {}
        for bar in daily:
            iso = bar.time.isocalendar()
            weeks.setdefault((iso.year, iso.week), []).append(bar)
        return [Candle(group[0].time, group[0].open, max(x.high for x in group), min(x.low for x in group), group[-1].close,
                       sum(x.volume for x in group)) for group in weeks.values()]

    def __call__(self) -> list[dict]:
        if self.exporter._mt5 is None and not self.exporter.connect(): return []
        from ..strategy.lsdf_engine import SYMBOLS
        portfolio = self.portfolio_status()
        if not portfolio or not portfolio.get("risk_data_complete", False):
            return []
        bars_by_symbol: dict[str, dict[str, list[Candle]]] = {}
        pools_by_symbol: dict[str, list] = {}
        broker_names: dict[str, str] = {}
        for symbol in SYMBOLS:
            if self.allowed_symbols is not None and symbol not in self.allowed_symbols:
                continue
            broker_symbol = symbol + self.broker_suffix
            bars = {tf: self._candles(self.exporter.bars(broker_symbol, tf, self.bars_per_timeframe)) for tf in ("M5", "M15", "H1", "H4", "D1")}
            if len(bars["M5"]) < 30 or len(bars["M15"]) < 30: continue
            pools = previous_day_pools(bars["H1"]) + tracked_session_pools(bars["M5"])
            pools += equal_level_pools(bars["H1"], tolerance=max((bars["H1"][-1].close * .0001), .00001))
            bars_by_symbol[symbol], pools_by_symbol[symbol], broker_names[symbol] = bars, pools, broker_symbol
        output = []
        for symbol, bars in bars_by_symbol.items():
            broker_symbol, pools = broker_names[symbol], pools_by_symbol[symbol]
            correlated = (("EURUSD", "GBPUSD"), ("NAS100", "SPX500", "US30"))
            group = next((g for g in correlated if symbol in g), ())
            related = {name: bars_by_symbol[name]["M5"] for name in group if name != symbol and name in bars_by_symbol}
            related_pools = {name: pools_by_symbol[name] for name in related}
            for tf in ("M5", "M15"):
                for setup in detect_setups(symbol, bars[tf], pools, timeframe=tf, htf={"D1": bars["D1"], "H4": bars["H4"], "W1": self._weekly(bars["D1"])},
                                            related=related, related_pools=related_pools):
                    try: price = self.exporter.current_price(broker_symbol)
                    except (ConnectionError, RuntimeError, OSError): price = None
                    price = price or bars[tf][-1].close
                    spec = self.exporter.contract(broker_symbol) or {}
                    if any(float(spec.get(key, 0) or 0) <= 0 for key in
                           ("tick_size", "tick_value", "contract_size", "volume_min", "volume_step")):
                        continue
                    output.append({**portfolio, "setup": setup,
                                   "setup_at": bars[tf][setup.fvg_index].time.isoformat(),
                                   "contract": spec, "broker_symbol": broker_symbol,
                                   "current_price": price,
                                   "features": {"score": setup.score, "atr": setup.atr, "fvg_width": setup.fvg_high-setup.fvg_low,
                                                "displacement": setup.atr, "side_long": float(setup.side == "long")}})
        return output

    def portfolio_status(self) -> dict:
        """Read terminal equity, open positions, and today's realized deal PnL."""
        if self.exporter._mt5 is None and not self.exporter._mcp_connected:
            if not self.exporter.connect(): return {}
        account = {}
        if self.exporter._mt5 is None:
            account = self.exporter.account_status()
            if not account or not account.get("account_data_complete", False) or not account.get("positions_data_complete", False): return {}
            equity = float(account.get("equity", 0)); balance = float(account.get("balance", 0))
            login = int(account.get("account_login", 0)); open_positions = int(account.get("open_positions", 0))
            positions = account.get("mt5_positions", [])
        else:
            mt5 = self.exporter._mt5
            info = mt5.account_info()
            if info is None: return {}
            equity, balance, login = float(info.equity), float(info.balance), int(info.login)
            positions, orders = mt5.positions_get(), mt5.orders_get()
            if positions is None or orders is None: return {}
            open_positions = len(positions)+len(orders)
        now = datetime.now(timezone.utc)
        position_rows = [p._asdict() if hasattr(p, "_asdict") else p for p in positions]

        def incomplete(source: str) -> dict:
            return {"open_positions": open_positions, "daily_pnl": None, "daily_realized_pnl": None,
                    "equity": equity, "balance": balance, "mt5_positions": position_rows,
                    "account_login": login, "risk_data_complete": False,
                    "daily_pnl_source": source, "pnl_complete": False}

        if not self.broker_timezone:
            return incomplete("unavailable_broker_timezone")
        try:
            day_start, day_end = broker_day_bounds(now, self.broker_timezone)
            get_deals = getattr(self.exporter, "history_deals", None)
            raw_deals: Any = get_deals(day_start, day_end) if callable(get_deals) else None
            deals = deals_in_broker_day(raw_deals, day_start, day_end)
            realized = realized_pnl_from_deals(deals, self.exporter._mt5)
        except (OSError, RuntimeError, ConnectionError, ValueError, TypeError):
            return incomplete("unavailable_mt5_history")
        if realized is None:
            return incomplete("unavailable_mt5_history")
        mt5 = self.exporter._mt5
        window_trades = int(account.get("trades_this_window", 0)) if mt5 is None else 0
        if mt5 is not None:
            for deal in deals or ():
                entry = getattr(deal, "entry", None)
                if entry in (getattr(mt5, "DEAL_ENTRY_IN", 0), getattr(mt5, "DEAL_ENTRY_INOUT", 2)):
                    stamp = datetime.fromtimestamp(float(getattr(deal, "time", 0)), timezone.utc)
                    if active_window(stamp) == active_window(now) and active_window(now) is not None:
                        window_trades += 1
        peak_path = Path(os.getenv("FUND_STATE_DIR", str(Path(__file__).resolve().parents[2] / "fund_state"))) / f"peak_equity_{login}.txt"
        try: peak = max(equity, self.baseline_equity, float(peak_path.read_text(encoding="utf-8")))
        except (OSError, ValueError): peak = max(equity, self.baseline_equity)
        peak_path.parent.mkdir(parents=True, exist_ok=True); peak_path.write_text(str(peak), encoding="utf-8")
        return {"open_positions": open_positions, "daily_pnl": realized + (equity - balance),
                "daily_realized_pnl": realized, "daily_pnl_source": "mt5_history_deals", "pnl_complete": True,
                "broker_day_start": day_start.isoformat(), "broker_day_end": day_end.isoformat(),
                "equity": equity, "peak_equity": peak, "balance": balance,
                "mt5_positions": position_rows, "account_login": login, "trades_this_window": window_trades,
                "risk_data_complete": True}
