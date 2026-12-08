"""FastMCP ASTRO interface and shadow execution ledger."""
from __future__ import annotations
import csv
import os
from .quant.model import SetupEdgeModel
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from typing import Callable, Mapping
from zoneinfo import ZoneInfo

from .quant.model import predict_setup_edge
from .shield import AccountProfile, Shield, active_window, load_calendar
from .strategy.lsdf_engine import Setup, pending_invalidated
from .bridge.scan_provider import MT5ScanProvider
from .bridge.mt5_bridge import MT5Bridge

LIVE_TRADING_ENABLED = os.getenv("LIVE_TRADING_ENABLED", "false").strip().lower() == "true"
STATE_DIR = Path(os.getenv("FUND_STATE_DIR", "fund_state"))
LOCK = RLock()

class FundService:
    def __init__(self, *, data_provider: Callable | None = None, state_dir: str | Path = STATE_DIR,
                 profile: AccountProfile | None = None, live_enabled: bool | None = None, mt5_bridge=None,
                 calendar_path: str | Path = "config/calendar.toml", clock: Callable | None = None):
        if profile is None and Path("config/accounts.toml").exists():
            profile = AccountProfile.from_toml("config/accounts.toml", os.getenv("FUND_ACCOUNT_ID", "default"))
        self.profile = profile or AccountProfile(); self.shield = Shield(self.profile)
        self.data_provider = data_provider or MT5ScanProvider(baseline_equity=self.profile.balance,
                                                              broker_suffix=os.getenv("MT5_SYMBOL_SUFFIX", ""))
        self.state_dir = Path(state_dir); self.state_dir.mkdir(parents=True, exist_ok=True)
        self.live_enabled = LIVE_TRADING_ENABLED if live_enabled is None else live_enabled
        self.mt5_bridge, self.calendar_path = mt5_bridge, Path(calendar_path)
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.signals: dict[str, dict] = {}; self.executed: set[str] = set()
        self.traded_windows: set[tuple[str, str]] = set(); self.open_positions = 0
        self.trades_path = self.state_dir / "trades.csv"
        if self.trades_path.exists():
            with self.trades_path.open(newline="", encoding="utf-8") as f:
                for trade in csv.DictReader(f):
                    if trade.get("signal_id"):
                        self.executed.add(trade["signal_id"])
                        stamp = str(trade.get("executed_at", ""))
                        if stamp:
                            self.traded_windows.add((stamp[:10], trade.get("window", "")))
                        self.open_positions = max(self.open_positions, 1)

    def scan_active_windows(self, now: datetime | None = None) -> list[dict]:
        now = now or datetime.now(timezone.utc)
        window = active_window(now)
        if not window: return []
        output = []
        for record in self.data_provider():
            setup = record.get("setup")
            if not isinstance(setup, Setup) or setup.score < 8.0: continue
            if pending_invalidated(setup, float(record.get("current_price", setup.entry)), session_ended=False): continue
            edge = predict_setup_edge(record.get("features", {}))
            if edge["expected_r"] <= 0: continue
            spec = record.get("contract", {})
            decision = self.shield.evaluate(now=now, entry=setup.entry, stop=setup.stop_loss, take_profit=setup.take_profit,
                tick_size=spec.get("tick_size", 0), tick_value=spec.get("tick_value", 0), volume_min=spec.get("volume_min", 0),
                volume_step=spec.get("volume_step", 0), open_positions=max(self.open_positions, record.get("open_positions", 0)),
                trades_this_window=max(record.get("trades_this_window", 0), int((now.date().isoformat(), window) in self.traded_windows)), daily_pnl=record.get("daily_pnl", 0),
                equity=record.get("equity"), peak_equity=record.get("peak_equity"),
                events=record.get("events", self._events()), active=True, live_enabled=self.live_enabled, side=setup.side)
            if not decision.allowed: continue
            signal = {"signal_id": setup.signal_id, "symbol": setup.symbol, "broker_symbol": record.get("broker_symbol", setup.symbol),
                      "timeframe": setup.timeframe, "side": setup.side, "score": setup.score, "entry": setup.entry,
                      "stop_loss": setup.stop_loss, "take_profit": setup.take_profit, "lot_size": decision.lot_size,
                      "win_prob": edge["win_prob"], "expected_r": edge["expected_r"], "window": window,
                      "created_at": now.isoformat(), "status": "approved", "contract": spec}
            self.signals[signal["signal_id"]] = signal; output.append(signal.copy())
        return output

    def _events(self):
        return load_calendar(self.calendar_path) if self.calendar_path.exists() else []

    def execute_approved_signal(self, signal_id: str, astro_rationale: str = "") -> dict:
        with LOCK:
            if signal_id in self.executed: raise ValueError("duplicate_order_id")
            signal = self.signals.get(signal_id)
            if not signal: raise KeyError("unknown or expired signal")
            now = self.clock()
            if active_window(now) != signal["window"]: raise PermissionError("session_window_closed")
            if signal["score"] < 8: raise PermissionError("score_below_threshold")
            record = next((r for r in self.data_provider() if getattr(r.get("setup"), "signal_id", None) == signal_id), None)
            if not record: raise PermissionError("signal_no_longer_present")
            setup = record["setup"]
            spec = record.get("contract", {})
            decision = self.shield.evaluate(now=now, entry=signal["entry"], stop=signal["stop_loss"], take_profit=signal["take_profit"],
                tick_size=spec.get("tick_size", 0), tick_value=spec.get("tick_value", 0), volume_min=spec.get("volume_min", 0),
                volume_step=spec.get("volume_step", 0), open_positions=max(self.open_positions, record.get("open_positions", 0)),
                trades_this_window=max(record.get("trades_this_window", 0), int((now.date().isoformat(), signal["window"]) in self.traded_windows)), daily_pnl=record.get("daily_pnl", 0),
                equity=record.get("equity"), peak_equity=record.get("peak_equity"), events=record.get("events", self._events()), active=True,
                side=signal["side"])
            if pending_invalidated(setup, float(record.get("current_price", setup.entry)), session_ended=False):
                raise PermissionError("pending_setup_invalidated")
            if not decision.allowed: raise PermissionError(decision.reason)
            if abs(decision.lot_size - signal["lot_size"]) > 1e-8: raise PermissionError("lot_size_changed")
            live = bool(self.live_enabled and self.mt5_bridge and self.mt5_bridge.enabled)
            if self.live_enabled and (self.mt5_bridge is None or not self.mt5_bridge.enabled):
                raise PermissionError("live_trading_enabled_but_mt5_bridge_not_configured")
            fill = self.mt5_bridge.place_bracket(signal, signal["lot_size"]) if live else {"mode": "shadow", "fill_price": signal["entry"]}
            row = {**signal, "mode": "live" if live else "shadow", "fill": str(fill), "astro_rationale": astro_rationale,
                   "executed_at": now.isoformat(), "status": "submitted" if live else "shadow_filled"}
            self._append_trade(row); self.executed.add(signal_id); self.traded_windows.add((now.date().isoformat(), signal["window"]))
            self.open_positions += 1
            return row

    def _append_trade(self, row):
        cols = ["signal_id", "symbol", "side", "entry", "stop_loss", "take_profit", "lot_size", "score", "window", "mode", "fill", "astro_rationale", "executed_at", "status"]
        new = not self.trades_path.exists()
        with self.trades_path.open("a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=cols); w.writeheader() if new else None; w.writerow({k: row.get(k, "") for k in cols})

    def get_portfolio_status(self) -> dict:
        rows = []
        if self.trades_path.exists():
            with self.trades_path.open(newline="", encoding="utf-8") as f: rows = list(csv.DictReader(f))
        today = datetime.now(timezone.utc).date().isoformat()
        todays = [r for r in rows if str(r.get("executed_at", "")).startswith(today)]
        provider = getattr(self.data_provider, "portfolio_status", None)
        account = provider() if callable(provider) else {}
        open_positions = int(account.get("open_positions", self.open_positions))
        daily_pnl = float(account.get("daily_pnl", sum(float(r.get("pnl", 0) or 0) for r in todays)))
        equity, peak = account.get("equity"), account.get("peak_equity")
        drawdown = max(0.0, float(peak)-float(equity)) if equity is not None and peak is not None else 0.0
        return {"account_id": self.profile.account_id, "open_positions": open_positions, "daily_pnl": daily_pnl,
                "daily_loss_limit": self.profile.balance*self.profile.daily_loss_fraction,
                "drawdown_limit": self.profile.balance*self.profile.max_drawdown_fraction,
                "daily_loss_remaining": max(0.0, self.profile.balance*self.profile.daily_loss_fraction + daily_pnl),
                "drawdown": drawdown, "kill_switch": drawdown >= self.profile.balance*self.profile.max_drawdown_fraction,
                "recent_trades": todays[-20:], "equity": equity, "account_login": account.get("account_login")}

    def log_session_review(self, notes: str) -> dict:
        path = self.state_dir / "learning.md"
        with path.open("a", encoding="utf-8") as f:
            f.write(f"\n## {self.clock().isoformat()}\n\n{notes.strip()}\n")
        return {"saved": True, "path": str(path)}

mt5_bridge = MT5Bridge(enabled=LIVE_TRADING_ENABLED, terminal_path=os.getenv("MT5_TERMINAL_PATH"),
                       login=int(os.environ["MT5_LOGIN"]) if os.getenv("MT5_LOGIN") else None,
                       password=os.getenv("MT5_PASSWORD"), server=os.getenv("MT5_SERVER"))
service = FundService(mt5_bridge=mt5_bridge)
if os.getenv("PHANTOM_MODEL_PATH"):
    _loaded_model = SetupEdgeModel.load(os.environ["PHANTOM_MODEL_PATH"])
    predict_setup_edge = _loaded_model.predict_setup_edge
try:
    from fastmcp import FastMCP
    mcp = FastMCP("phantom-fund")
    @mcp.tool()
    def scan_active_windows() -> list[dict]: return service.scan_active_windows()
    @mcp.tool()
    def execute_approved_signal(signal_id: str, astro_rationale: str = "") -> dict: return service.execute_approved_signal(signal_id, astro_rationale)
    @mcp.tool()
    def get_portfolio_status() -> dict: return service.get_portfolio_status()
    @mcp.tool()
    def log_session_review(notes: str) -> dict: return service.log_session_review(notes)
except ImportError:
    mcp = None

def main():
    if mcp is None: raise RuntimeError("Install the optional fastmcp dependency to run the MCP server")
    transport = os.getenv("PHANTOM_MCP_TRANSPORT", "stdio")
    if transport in ("http", "streamable-http"):
        mcp.run(transport=transport, host=os.getenv("PHANTOM_MCP_HOST", "127.0.0.1"),
               port=int(os.getenv("PHANTOM_MCP_PORT", "8000")))
    else:
        mcp.run()

if __name__ == "__main__": main()
