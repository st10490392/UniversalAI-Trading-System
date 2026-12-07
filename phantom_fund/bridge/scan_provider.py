"""Build approved scan candidates from terminal history, without submitting orders."""
from __future__ import annotations
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..quant.exporter import MT5Exporter
from ..strategy.lsdf_engine import Candle, detect_setups, equal_level_pools, previous_day_pools, tracked_session_pools

class MT5ScanProvider:
    def __init__(self, *, exporter: MT5Exporter | None = None, broker_suffix: str = "", bars_per_timeframe: int = 1200):
        self.exporter = exporter or MT5Exporter()
        self.broker_suffix, self.bars_per_timeframe = broker_suffix, bars_per_timeframe

    @staticmethod
    def _candles(rows: list[dict[str, Any]]) -> list[Candle]:
        from datetime import datetime
        result = []
        for row in rows:
            stamp = row.get("time")
            if isinstance(stamp, (int, float)): stamp = datetime.fromtimestamp(stamp, timezone.utc)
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
        bars_by_symbol: dict[str, dict[str, list[Candle]]] = {}
        pools_by_symbol: dict[str, list] = {}
        broker_names: dict[str, str] = {}
        for symbol in SYMBOLS:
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
            group = next(g for g in correlated if symbol in g)
            related = {name: bars_by_symbol[name]["M5"] for name in group if name != symbol and name in bars_by_symbol}
            related_pools = {name: pools_by_symbol[name] for name in related}
            for tf in ("M5", "M15"):
                for setup in detect_setups(symbol, bars[tf], pools, timeframe=tf, htf={"D1": bars["D1"], "H4": bars["H4"], "W1": self._weekly(bars["D1"])},
                                            related=related, related_pools=related_pools):
                    mt5 = self.exporter._mt5
                    tick = mt5.symbol_info_tick(broker_symbol) if mt5 else None
                    price = ((tick.bid + tick.ask) / 2) if tick else bars[tf][-1].close
                    output.append({**portfolio, "setup": setup, "contract": self.exporter.contract(broker_symbol) or {}, "broker_symbol": broker_symbol,
                                   "current_price": price,
                                   "features": {"score": setup.score, "atr": setup.atr, "fvg_width": setup.fvg_high-setup.fvg_low,
                                                "displacement": setup.atr, "side_long": float(setup.side == "long")}})
        return output

    def portfolio_status(self) -> dict:
        """Read terminal equity, open positions, and today's realized deal PnL."""
        mt5 = self.exporter._mt5
        if mt5 is None:
            if not self.exporter.connect(): return {}
            mt5 = self.exporter._mt5
        info = mt5.account_info()
        if info is None: return {}
        now = datetime.now(timezone.utc)
        today = datetime(now.year, now.month, now.day, tzinfo=timezone.utc)
        deals = mt5.history_deals_get(today, now) or []
        pnl = 0.0
        for deal in deals:
            if getattr(deal, "type", -1) in (getattr(mt5, "DEAL_TYPE_BUY", 0), getattr(mt5, "DEAL_TYPE_SELL", 1)):
                pnl += float(getattr(deal, "profit", 0)) + float(getattr(deal, "commission", 0)) + float(getattr(deal, "swap", 0))
        equity = float(info.equity)
        peak_path = Path("fund_state") / f"peak_equity_{int(info.login)}.txt"
        try: peak = max(equity, float(peak_path.read_text(encoding="utf-8")))
        except (OSError, ValueError): peak = equity
        peak_path.parent.mkdir(parents=True, exist_ok=True); peak_path.write_text(str(peak), encoding="utf-8")
        positions = mt5.positions_get() or []
        return {"open_positions": len(positions), "daily_pnl": pnl + (equity - float(info.balance)),
                "equity": equity, "peak_equity": peak, "balance": float(info.balance),
                "mt5_positions": [p._asdict() for p in positions], "account_login": int(info.login)}
