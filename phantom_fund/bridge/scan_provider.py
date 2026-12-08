"""Build approved scan candidates from terminal history, without submitting orders."""
from __future__ import annotations
import os
from datetime import datetime, time, timezone
from pathlib import Path
from typing import Any

from ..quant.exporter import MT5Exporter
from .mt5_mcp_client import MT5MCPClient
from ..strategy.lsdf_engine import Candle, detect_setups, equal_level_pools, previous_day_pools, tracked_session_pools
from ..shield import SAST, active_window

class MT5ScanProvider:
    def __init__(self, *, exporter: MT5Exporter | None = None, broker_suffix: str = "", bars_per_timeframe: int = 1200,
                 baseline_equity: float = 5000.0, allowed_symbols: tuple[str, ...] | None = None):
        self.exporter = exporter or MT5Exporter(mcp_client=MT5MCPClient.from_env())
        self.broker_suffix, self.bars_per_timeframe = broker_suffix, bars_per_timeframe
        self.baseline_equity = baseline_equity
        self.allowed_symbols = tuple(allowed_symbols) if allowed_symbols is not None else None

    @staticmethod
    def _candles(rows: list[dict[str, Any]]) -> list[Candle]:
        from datetime import datetime
        result = []
        for row in rows:
            stamp = row.get("time")
            if isinstance(stamp, (int, float)): stamp = datetime.fromtimestamp(stamp, timezone.utc)
            elif isinstance(stamp, str):
                try: stamp = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
                except ValueError: continue
            elif isinstance(stamp, datetime) and stamp.tzinfo is None: stamp = stamp.replace(tzinfo=timezone.utc)
            if not isinstance(stamp, datetime): continue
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
        if self.exporter._mt5 is None:
            account = self.exporter.account_status()
            if not account or not account.get("risk_data_complete", False): return {}
            equity = float(account.get("equity", 0)); balance = float(account.get("balance", 0))
            login = int(account.get("account_login", 0)); open_positions = int(account.get("open_positions", 0))
            positions = account.get("mt5_positions", [])
        else:
            mt5 = self.exporter._mt5
            info = mt5.account_info()
            if info is None: return {}
            equity, balance, login = float(info.equity), float(info.balance), int(info.login)
            positions, orders = mt5.positions_get() or [], mt5.orders_get() or []
            open_positions = len(positions)+len(orders)
        now = datetime.now(timezone.utc)
        today_sast = now.astimezone(SAST).date()
        today = datetime.combine(today_sast, time.min, SAST).astimezone(timezone.utc)
        pnl = 0.0
        mt5 = self.exporter._mt5
        window_trades = 0
        if mt5 is not None:
            deals = mt5.history_deals_get(today, now)
            if deals is None: return {}
            for deal in deals:
                if getattr(deal, "type", -1) in (getattr(mt5, "DEAL_TYPE_BUY", 0), getattr(mt5, "DEAL_TYPE_SELL", 1)):
                    pnl += float(getattr(deal, "profit", 0)) + float(getattr(deal, "commission", 0)) + float(getattr(deal, "swap", 0))
                entry = getattr(deal, "entry", None)
                if entry in (getattr(mt5, "DEAL_ENTRY_IN", 0), getattr(mt5, "DEAL_ENTRY_INOUT", 2)):
                    stamp = datetime.fromtimestamp(float(getattr(deal, "time", 0)), timezone.utc)
                    if active_window(stamp) == active_window(now) and active_window(now) is not None:
                        window_trades += 1
        else:
            pnl = float(account.get("daily_pnl", 0) or 0)
        peak_path = Path(os.getenv("FUND_STATE_DIR", str(Path(__file__).resolve().parents[2] / "fund_state"))) / f"peak_equity_{login}.txt"
        try: peak = max(equity, self.baseline_equity, float(peak_path.read_text(encoding="utf-8")))
        except (OSError, ValueError): peak = max(equity, self.baseline_equity)
        peak_path.parent.mkdir(parents=True, exist_ok=True); peak_path.write_text(str(peak), encoding="utf-8")
        position_rows = [p._asdict() if hasattr(p, "_asdict") else p for p in positions]
        return {"open_positions": open_positions, "daily_pnl": pnl + (equity - balance),
                "equity": equity, "peak_equity": peak, "balance": balance,
                "mt5_positions": position_rows, "account_login": login, "trades_this_window": window_trades,
                "risk_data_complete": True}
