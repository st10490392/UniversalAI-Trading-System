"""FastMCP ASTRO interface and shadow execution ledger."""
from __future__ import annotations
import csv
import json
import math
import os
import pickle
import sqlite3
from contextlib import contextmanager
from .quant.model import SetupEdgeModel
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from threading import RLock
from typing import Any, Callable, Mapping, cast
from zoneinfo import ZoneInfo

from .quant.model import predict_setup_edge as _default_predict_setup_edge
from .shield import AccountProfile, AccountRegistry, Shield, SAST, active_window, load_calendar
from .strategy.lsdf_engine import Setup, pending_invalidated
from .bridge.scan_provider import MT5ScanProvider
from .bridge.mt5_bridge import MT5Bridge
from .time_utils import parse_aware_iso8601

LIVE_TRADING_ENABLED = os.getenv("LIVE_TRADING_ENABLED", "false").strip().lower() == "true"
PROJECT_ROOT = Path(__file__).resolve().parents[1]
ACCOUNTS_FILE = Path(os.getenv("PHANTOM_ACCOUNTS_FILE", str(PROJECT_ROOT / "config" / "accounts.toml")))
STATE_DIR = Path(os.getenv("FUND_STATE_DIR", str(PROJECT_ROOT / "fund_state")))
MODEL_PATH = Path(os.getenv("PHANTOM_MODEL_PATH", str(STATE_DIR / "setup_edge.pkl")))
LOCK = RLock()
_loaded_model: SetupEdgeModel | None = None
_loaded_model_mtime_ns: int | None = None


def predict_setup_edge(features: Mapping) -> dict[str, float]:
    """Load a nightly model atomically when its artifact changes; fail closed otherwise."""
    global _loaded_model, _loaded_model_mtime_ns
    with LOCK:
        try:
            artifact_mtime = MODEL_PATH.stat().st_mtime_ns
        except OSError:
            artifact_mtime = None
        if artifact_mtime != _loaded_model_mtime_ns:
            try:
                _loaded_model = SetupEdgeModel.load(MODEL_PATH) if artifact_mtime is not None else None
            except (OSError, ValueError, EOFError, ImportError, AttributeError, pickle.UnpicklingError):
                _loaded_model = None
            _loaded_model_mtime_ns = artifact_mtime
        if _loaded_model is None:
            return _default_predict_setup_edge(features)
        return _loaded_model.predict_setup_edge(features)

class FundService:
    @staticmethod
    def _signal_id(record: Mapping) -> str:
        setup = record.get("setup")
        base = getattr(setup, "signal_id", "")
        stamp = record.get("setup_at")
        # Array indices slide as fixed-length history advances; event identity must not.
        return f"{setup.symbol}:{setup.timeframe}:{setup.side}:{stamp}" if stamp else base

    def __init__(self, *, data_provider: Callable | None = None, state_dir: str | Path = STATE_DIR,
                 profile: AccountProfile | None = None, account_registry: AccountRegistry | None = None,
                 live_enabled: bool | None = None, mt5_bridge=None,
                 calendar_path: str | Path = PROJECT_ROOT / "config" / "calendar.toml", clock: Callable | None = None):
        accounts = account_registry or (AccountRegistry.from_toml(ACCOUNTS_FILE) if ACCOUNTS_FILE.exists() else None)
        if profile is None and accounts is not None:
            profile = accounts.profile(os.getenv("FUND_ACCOUNT_ID", "default"))
        self.profile = profile or AccountProfile(); self.shield = Shield(self.profile)
        self.accounts = AccountRegistry({**(dict(accounts.profiles) if accounts else {}),
                                         self.profile.account_id: self.profile})
        self.data_provider = data_provider or MT5ScanProvider(baseline_equity=self.profile.balance,
                                                              broker_suffix=os.getenv("MT5_SYMBOL_SUFFIX", ""),
                                                              allowed_symbols=self.accounts.all_allowed_symbols,
                                                              broker_timezone=self.profile.broker_timezone)
        self.state_dir = Path(state_dir); self.state_dir.mkdir(parents=True, exist_ok=True)
        self.live_enabled = LIVE_TRADING_ENABLED if live_enabled is None else live_enabled
        self.mt5_bridge, self.calendar_path = mt5_bridge, Path(calendar_path)
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.signals: dict[str, dict] = {}; self.account_signals: dict[str, dict[str, dict]] = {}
        self.executed: set[str] = set()
        self.traded_windows: set[tuple[str, str]] = set(); self.open_positions = 0
        self.trades_path = self.state_dir / "trades.csv"
        self.receipts_path = self.state_dir / "directive_receipts.sqlite3"
        with self._receipts() as db:
            db.execute("CREATE TABLE IF NOT EXISTS receipts (account_id TEXT NOT NULL, signal_id TEXT NOT NULL, owner TEXT NOT NULL, status TEXT NOT NULL, detail TEXT NOT NULL, PRIMARY KEY(account_id, signal_id))")
        if self.trades_path.exists():
            with self.trades_path.open(newline="", encoding="utf-8") as f:
                for trade in csv.DictReader(f):
                    if trade.get("signal_id"):
                        self.executed.add(trade["signal_id"])
                        stamp = str(trade.get("executed_at", ""))
                        if stamp:
                            self.traded_windows.add((stamp[:10], trade.get("window", "")))
                        self.open_positions = max(self.open_positions, 1)

    @contextmanager
    def _receipts(self):
        db = sqlite3.connect(self.receipts_path, timeout=15)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def directive_receipt(self, account_id: str, signal_id: str):
        with self._receipts() as db:
            row = db.execute("SELECT * FROM receipts WHERE account_id=? AND signal_id=?", (account_id, signal_id)).fetchone()
            return dict(row) if row else None

    def claim_directive(self, account_id: str, signal_id: str, owner: str) -> bool:
        # Reservations never expire/release automatically: an ambiguous send cannot retry.
        with self._receipts() as db:
            return db.execute("INSERT OR IGNORE INTO receipts VALUES (?, ?, ?, 'reserved', '')", (account_id, signal_id, owner)).rowcount == 1

    def acknowledge_directive(self, account_id: str, signal_id: str, status: str, detail: str):
        with self._receipts() as db:
            row = db.execute("SELECT status FROM receipts WHERE account_id=? AND signal_id=?", (account_id, signal_id)).fetchone()
            if row and row['status'] in ('filled', 'rejected') and row['status'] != status:
                raise ValueError("directive already finalized")
            if row and row['status'] == 'submitted' and status in ('received', 'reserved'):
                raise ValueError("directive already submitted")
            db.execute("INSERT INTO receipts VALUES (?, ?, 'receiver', ?, ?) ON CONFLICT(account_id,signal_id) DO UPDATE SET status=excluded.status, detail=excluded.detail", (account_id, signal_id, status, detail))

    def verify_live_setup(self) -> dict:
        """Fail closed unless local MT5 and the verified contest contract match config."""
        if not self.live_enabled or self.profile.account_login != 201145482:
            raise RuntimeError("live mode is not bound to verified Headway contest account 201145482")
        exporter = getattr(self.data_provider, "exporter", None)
        if exporter is None or not exporter.connect() or exporter._mt5 is None:
            raise RuntimeError("local MetaTrader5 API is unavailable")
        mt5 = exporter._mt5
        account = mt5.account_info()
        terminal = mt5.terminal_info()
        contest_mode = getattr(mt5, "ACCOUNT_TRADE_MODE_CONTEST", None)
        if account is None or terminal is None or contest_mode is None:
            raise RuntimeError("MT5 account/terminal verification fields are unavailable")
        if (int(account.login) != self.profile.account_login or str(account.server) != self.profile.server or
                int(account.trade_mode) != int(contest_mode) or str(account.currency) != self.profile.currency or
                not math.isfinite(float(account.balance)) or float(account.balance) <= 0 or
                int(account.leverage) != self.profile.leverage):
            raise RuntimeError("active MT5 account does not match the verified contest account profile")
        if not bool(getattr(account, "trade_allowed", False)) or not bool(getattr(terminal, "trade_allowed", False)):
            raise RuntimeError("MT5 trading is not enabled for the verified contest account")

        instrument_path = PROJECT_ROOT / "config" / "headway_contest_instruments.json"
        instruments = json.loads(instrument_path.read_text(encoding="utf-8"))
        configured_symbols = {str(item.get("symbol", "")) for item in instruments.get("allowed_symbols", [])}
        if (int(instruments.get("account_login", 0)) != self.profile.account_login or
                configured_symbols != set(self.profile.allowed_symbols)):
            raise RuntimeError("contest instrument allowlist does not match the account profile")
        specs = {}
        for configured in instruments.get("allowed_symbols", []):
            symbol = configured.get("symbol", "")
            if not configured.get("verified") or configured.get("asset_class") != "forex":
                raise RuntimeError(f"instrument is not verified as Forex: {symbol}")
            live = exporter.contract(symbol)
            if not live or any(float(live.get(k, 0)) <= 0 for k in
                               ("tick_size", "tick_value", "contract_size", "volume_min", "volume_step")):
                raise RuntimeError(f"live contract fields are incomplete for {symbol}")
            for key in ("tick_size", "tick_value", "contract_size", "volume_min", "volume_step"):
                if not math.isclose(float(live[key]), float(configured[key]), rel_tol=1e-9, abs_tol=1e-12):
                    raise RuntimeError(f"live contract changed for {symbol}: {key}")
            specs[symbol] = live
        return {"account_login": int(account.login), "account_name": str(account.name),
                "server": str(account.server), "balance": float(account.balance),
                "currency": str(account.currency), "leverage": int(account.leverage), "symbols": specs}

    def scan_active_windows(self, now: datetime | None = None) -> list[dict]:
        return self.scan_for_account(self.profile.account_id, now)

    def scan_for_account(self, account_id: str, now: datetime | None = None) -> list[dict]:
        """Create directives using only the named account's Shield profile."""
        profile = self.accounts.profile(account_id)
        primary = account_id == self.profile.account_id
        cache = self.signals if primary else self.account_signals.setdefault(account_id, {})
        now = now or self.clock()
        with LOCK:
            return self._scan_profile(profile, now,
                live_enabled=bool(self.live_enabled and profile.live_trading_enabled), cache=cache, primary=primary)

    def scan_all_accounts(self, now: datetime | None = None) -> dict[str, list[dict]]:
        """Evaluate one read-only market snapshot under each isolated account policy."""
        now = now or self.clock()
        with LOCK:
            records = list(self.data_provider()) if active_window(now) else []
            output = {}
            for account_id, profile in self.accounts.profiles.items():
                primary = account_id == self.profile.account_id
                cache = self.signals if primary else self.account_signals.setdefault(account_id, {})
                output[account_id] = self._scan_profile(profile, now,
                    live_enabled=bool(self.live_enabled and profile.live_trading_enabled),
                    cache=cache, primary=primary, records=records)
            return output

    def _scan_profile(self, profile: AccountProfile, now: datetime, *, live_enabled: bool,
                      cache: dict[str, dict], primary: bool, records=None) -> list[dict]:
        cache.clear()
        window = active_window(now)
        if not window or not profile.active: return []
        shield = self.shield if profile.account_id == self.profile.account_id else Shield(profile)
        output = []
        for record in self.data_provider() if records is None else records:
            setup = record.get("setup")
            setup_at = record.get("setup_at")
            if setup_at is not None:
                try:
                    parse_aware_iso8601(setup_at)
                except (TypeError, ValueError):
                    continue
            if (not isinstance(setup, Setup) or not isinstance(setup.score, (int, float)) or
                not math.isfinite(setup.score) or not 8.0 <= setup.score <= 10.0): continue
            if not profile.allows(setup.symbol): continue
            if live_enabled and record.get("account_login") != profile.account_login:
                continue
            pnl_source = record.get("daily_pnl_source")
            pnl_complete = pnl_source == "mt5_history_deals" and record.get("risk_data_complete") is True
            if live_enabled and (record.get("equity") is None or record.get("daily_pnl") is None or not pnl_complete):
                continue
            if pending_invalidated(setup, float(record.get("current_price", setup.entry)), session_ended=False): continue
            edge = predict_setup_edge(record.get("features", {}))
            if (any(not isinstance(edge.get(key), (int, float)) or not math.isfinite(edge[key])
                    for key in ("expected_r", "win_prob")) or
                edge["expected_r"] <= 0 or not 0 <= edge["win_prob"] <= 1): continue
            spec = record.get("contract", {})
            if live_enabled and (spec.get("spread") is None or spec.get("volume_max") is None):
                continue
            # Shared market data is portable; another account's risk state is not.
            own_risk = (record.get("account_id") == profile.account_id or
                        (profile.account_login is not None and record.get("account_login") == profile.account_login) or
                        (primary and record.get("account_id") is None and record.get("account_login") is None))
            daily_pnl = record.get("daily_pnl", 0) if own_risk else 0
            equity = record.get("equity", profile.balance) if own_risk else profile.balance
            peak_equity = record.get("peak_equity", profile.balance) if own_risk else profile.balance
            positions = max(self.open_positions if primary and not live_enabled else 0,
                            record.get("open_positions", 0) if own_risk else 0)
            traded = int((now.astimezone(SAST).date().isoformat(), window) in self.traded_windows) if primary else 0
            observed_trades = record.get("trades_this_window", 0) if own_risk else 0
            decision = shield.evaluate(now=now, entry=setup.entry, stop=setup.stop_loss, take_profit=setup.take_profit,
                tick_size=spec.get("tick_size", 0), tick_value=spec.get("tick_value", 0), volume_min=spec.get("volume_min", 0),
                volume_step=spec.get("volume_step", 0), open_positions=positions,
                trades_this_window=max(observed_trades, traded), daily_pnl=daily_pnl,
                pnl_source=pnl_source, pnl_complete=pnl_complete,
                equity=equity, peak_equity=peak_equity, events=record.get("events", self._events()),
                active=True, live_enabled=live_enabled, side=setup.side, symbol=setup.symbol,
                spread=spec.get("spread"), volume_max=spec.get("volume_max"))
            if not decision.allowed: continue
            signal = {"signal_id": self._signal_id(record), "symbol": setup.symbol, "broker_symbol": record.get("broker_symbol", setup.symbol),
                      "timeframe": setup.timeframe, "side": setup.side, "score": setup.score, "entry": setup.entry,
                      "stop_loss": setup.stop_loss, "take_profit": setup.take_profit, "lot_size": decision.lot_size,
                      "win_prob": edge["win_prob"], "expected_r": edge["expected_r"], "window": window,
                      "created_at": now.isoformat(), "expires_at": (now + timedelta(minutes=15)).isoformat(),
                      "account_id": profile.account_id, "execution_enabled": live_enabled,
                      "risk_fraction": profile.risk_fraction, "max_risk_per_trade": profile.max_risk_per_trade,
                      "daily_loss_limit": profile.daily_loss_limit if profile.daily_loss_limit is not None else profile.balance * profile.daily_loss_fraction,
                      "max_drawdown_loss": profile.max_drawdown_loss if profile.max_drawdown_loss is not None else profile.balance * profile.max_drawdown_fraction,
                      "max_positions": profile.max_positions, "max_trades_per_window": profile.max_trades_per_window,
                      "allowed_symbols": list(profile.allowed_symbols), "status": "approved", "contract": spec}
            cache[signal["signal_id"]] = signal; output.append(signal.copy())
        return output

    def _events(self):
        return load_calendar(self.calendar_path) if self.calendar_path.exists() else []

    def execute_approved_signal(self, signal_id: str, astro_rationale: str = "") -> dict:
        with LOCK:
            if signal_id in self.executed: raise ValueError("duplicate_order_id")
            signal = self.signals.get(signal_id)
            if not signal: raise KeyError("unknown or expired signal")
            if self.live_enabled:
                if self.profile.live_trading_enabled is not True:
                    raise PermissionError("account_live_disabled")
                if signal.get("execution_enabled") is not True:
                    raise PermissionError("signal_execution_disabled")
            if signal.get("account_id", self.profile.account_id) != self.profile.account_id:
                raise PermissionError("signal_account_mismatch")
            now = self.clock()
            try:
                expiry = parse_aware_iso8601(signal.get("expires_at", ""))
                created_at = parse_aware_iso8601(signal.get("created_at", ""))
            except (TypeError, ValueError):
                raise PermissionError("signal_expired") from None
            if (expiry <= now or created_at > now or expiry <= created_at or
                    expiry - created_at > timedelta(minutes=15)):
                raise PermissionError("signal_expired")
            if not self.profile.allows(signal.get("symbol", "")):
                raise PermissionError("symbol_not_allowed_for_account")
            if active_window(now) != signal["window"]: raise PermissionError("session_window_closed")
            if not math.isfinite(signal["score"]) or not 8 <= signal["score"] <= 10:
                raise PermissionError("score_below_threshold")
            record = next((r for r in self.data_provider() if self._signal_id(r) == signal_id), None)
            if not record: raise PermissionError("signal_no_longer_present")
            if self.live_enabled and record.get("account_login") != self.profile.account_login:
                raise PermissionError("active_account_does_not_match_contest_profile")
            setup = record["setup"]
            spec = record.get("contract", {})
            pnl_source = record.get("daily_pnl_source")
            pnl_complete = pnl_source == "mt5_history_deals" and record.get("risk_data_complete") is True
            if self.live_enabled and (record.get("equity") is None or record.get("daily_pnl") is None or not pnl_complete or
                                      spec.get("spread") is None or spec.get("volume_max") is None):
                raise PermissionError("live_risk_data_unavailable")
            decision = self.shield.evaluate(now=now, entry=signal["entry"], stop=signal["stop_loss"], take_profit=signal["take_profit"],
                tick_size=spec.get("tick_size", 0), tick_value=spec.get("tick_value", 0), volume_min=spec.get("volume_min", 0),
                volume_step=spec.get("volume_step", 0), open_positions=max(self.open_positions if not self.live_enabled else 0, record.get("open_positions", 0)),
                trades_this_window=max(record.get("trades_this_window", 0), int((now.date().isoformat(), signal["window"]) in self.traded_windows)), daily_pnl=record.get("daily_pnl", 0),
                pnl_source=pnl_source, pnl_complete=pnl_complete,
                equity=record.get("equity"), peak_equity=record.get("peak_equity"), events=record.get("events", self._events()), active=True,
                side=signal["side"], symbol=signal["symbol"], live_enabled=self.live_enabled,
                spread=spec.get("spread"), volume_max=spec.get("volume_max"))
            if pending_invalidated(setup, float(record.get("current_price", setup.entry)), session_ended=False):
                raise PermissionError("pending_setup_invalidated")
            if not decision.allowed: raise PermissionError(decision.reason)
            if abs(decision.lot_size - signal["lot_size"]) > 1e-8: raise PermissionError("lot_size_changed")
            live = bool(self.live_enabled and self.mt5_bridge and self.mt5_bridge.enabled)
            if self.live_enabled and (self.mt5_bridge is None or not self.mt5_bridge.enabled):
                raise PermissionError("live_trading_enabled_but_mt5_bridge_not_configured")
            if live and (self.profile.account_login != 201145482 or self.profile.account_type != "contest" or
                         getattr(self.mt5_bridge, "expected_login", None) != 201145482):
                raise PermissionError("live_account_not_locked_to_verified_headway_contest")
            if not self.claim_directive(self.profile.account_id, signal_id, "mcp"):
                raise ValueError("duplicate_order_id")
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
        today = datetime.now(SAST).date().isoformat()
        todays = [r for r in rows if str(r.get("executed_at", "")).startswith(today)]
        provider = getattr(self.data_provider, "portfolio_status", None)
        account: Mapping[str, Any] = cast(Mapping[str, Any], provider() if callable(provider) else {})
        pnl_source = account.get("daily_pnl_source", "unavailable")
        open_positions = int(account.get("open_positions", self.open_positions))
        expected_login = self.profile.account_login
        observed_login_raw = account.get("account_login")
        observed_login = None
        if isinstance(observed_login_raw, int) and not isinstance(observed_login_raw, bool):
            observed_login = observed_login_raw
        elif isinstance(observed_login_raw, float) and math.isfinite(observed_login_raw) and observed_login_raw.is_integer():
            observed_login = int(observed_login_raw)
        elif isinstance(observed_login_raw, str) and observed_login_raw.strip().isdigit():
            observed_login = int(observed_login_raw.strip())
        account_identity_match = (None if expected_login is None else observed_login == expected_login)
        broker_start = broker_end = None
        broker_day_window_invalid = False
        try:
            has_broker_start = bool(account.get("broker_day_start"))
            has_broker_end = bool(account.get("broker_day_end"))
            if has_broker_start != has_broker_end:
                broker_day_window_invalid = True
            elif has_broker_start and has_broker_end:
                broker_start = parse_aware_iso8601(account["broker_day_start"])
                broker_end = parse_aware_iso8601(account["broker_day_end"])
                if (broker_start.utcoffset() is None or broker_end.utcoffset() is None or
                        broker_start.astimezone(timezone.utc) >= broker_end.astimezone(timezone.utc)):
                    broker_start = broker_end = None
                    broker_day_window_invalid = True
            elif self.profile.broker_timezone:
                zone = ZoneInfo(self.profile.broker_timezone)
                current_time = self.clock()
                if current_time.tzinfo is None or current_time.utcoffset() is None:
                    raise ValueError("timezone-aware clock required")
                now_utc = current_time.astimezone(timezone.utc)
                broker_now = now_utc.astimezone(zone)
                broker_start = datetime.combine(broker_now.date(), time.min, zone).astimezone(timezone.utc)
                broker_end = now_utc
                if broker_start >= broker_end:
                    broker_start = broker_end = None
                    broker_day_window_invalid = True
            elif pnl_source == "mt5_history_deals":
                broker_day_window_invalid = True
        except (KeyError, TypeError, ValueError, OSError):
            broker_start = broker_end = None
            broker_day_window_invalid = True
        broker_day_rows = []
        csv_timestamp_invalid = False
        for row in rows:
            if row.get("pnl") in (None, ""):
                continue
            # Entry time is not the realization date; require an explicit close/PnL time.
            realized_at = row.get("pnl_at") or row.get("closed_at", "")
            if not realized_at or broker_start is None or broker_end is None:
                csv_timestamp_invalid = True
                continue
            try:
                stamp = parse_aware_iso8601(realized_at)
                if broker_start <= stamp.astimezone(timezone.utc) < broker_end:
                    broker_day_rows.append(row)
            except (TypeError, ValueError):
                csv_timestamp_invalid = True
        raw_daily_pnl = account.get("daily_pnl")
        try:
            daily_pnl = float(raw_daily_pnl) if raw_daily_pnl is not None and math.isfinite(float(raw_daily_pnl)) else None
        except (TypeError, ValueError, OverflowError):
            daily_pnl = None
        csv_values = []
        csv_invalid = False
        for row in broker_day_rows:
            raw = row.get("pnl")
            if raw in (None, ""):
                continue
            try:
                value = float(raw)
                if not math.isfinite(value):
                    csv_invalid = True
                else:
                    csv_values.append(value)
            except (TypeError, ValueError, OverflowError):
                csv_invalid = True
        csv_realized = sum(csv_values) if csv_values and not csv_invalid else None
        if csv_realized is not None and not math.isfinite(csv_realized):
            csv_invalid = True
            csv_realized = None
        broker_realized = account.get("daily_realized_pnl")
        try:
            broker_realized = (float(broker_realized) if broker_realized is not None and
                               math.isfinite(float(broker_realized)) else None)
        except (TypeError, ValueError, OverflowError):
            broker_realized = None
        if broker_day_window_invalid:
            daily_pnl = None
            broker_realized = None
        broker_only_realized = (broker_realized - csv_realized
                                if broker_realized is not None and csv_realized is not None else None)
        broker_daily_pnl = daily_pnl
        floating_pnl = (broker_daily_pnl - broker_realized
                        if broker_daily_pnl is not None and broker_realized is not None else None)
        if floating_pnl is not None and not math.isfinite(floating_pnl):
            floating_pnl = None
        effective_realized_pnl = broker_realized
        csv_pnl_adjusted = False
        csv_reconciliation_invalid = bool(csv_invalid or csv_timestamp_invalid or broker_day_window_invalid)
        if csv_realized is not None and (broker_realized is None or floating_pnl is None):
            csv_reconciliation_invalid = True
        if csv_reconciliation_invalid:
            daily_pnl = None
        elif csv_realized is not None and broker_realized is not None and floating_pnl is not None:
            # Either ledger may mirror the other. Reconcile realized components
            # conservatively, then add floating P&L exactly once.
            effective_realized_pnl = min(broker_realized, csv_realized)
            csv_pnl_adjusted = csv_realized < broker_realized
            daily_pnl = effective_realized_pnl + floating_pnl
            if not math.isfinite(daily_pnl):
                daily_pnl = None
                csv_reconciliation_invalid = True
        identity_valid = account_identity_match is not False
        if not identity_valid:
            daily_pnl = broker_daily_pnl = broker_realized = effective_realized_pnl = floating_pnl = None
            broker_only_realized = None
            open_positions = None
            account_equity = account_balance = peak = None
            position_rows = []
        else:
            account_equity, account_balance = account.get("equity"), account.get("balance")
            peak = account.get("peak_equity")
            position_rows = account.get("mt5_positions", [])
        pnl_complete = bool(pnl_source == "mt5_history_deals" and daily_pnl is not None and
                            not csv_reconciliation_invalid and identity_valid and
                            account.get("risk_data_complete", broker_daily_pnl is not None))
        risk_data_complete = bool(pnl_complete and
                                  account.get("risk_data_complete", broker_daily_pnl is not None))
        drawdown_reference = float(peak) if peak is not None else self.profile.balance
        drawdown = max(0.0, drawdown_reference-float(account_equity)) if account_equity is not None else None
        daily_limit = self.profile.daily_loss_limit if self.profile.daily_loss_limit is not None else self.profile.balance*self.profile.daily_loss_fraction
        drawdown_limit = self.profile.max_drawdown_loss if self.profile.max_drawdown_loss is not None else self.profile.balance*self.profile.max_drawdown_fraction
        operator_remaining = (self.shield.operator_floor_remaining(datetime.now(timezone.utc), account_equity)
                              if identity_valid else None)
        daily_remaining = max(0.0, daily_limit + daily_pnl) if daily_pnl is not None else None
        if operator_remaining is not None and daily_remaining is not None:
            daily_remaining = min(daily_remaining, operator_remaining)
        return {"account_id": self.profile.account_id, "open_positions": open_positions, "daily_pnl": daily_pnl,
                "broker_daily_pnl": broker_daily_pnl, "daily_realized_pnl": broker_realized,
                "effective_realized_pnl": effective_realized_pnl, "floating_pnl": floating_pnl,
                "daily_pnl_source": pnl_source, "pnl_complete": pnl_complete,
                "effective_daily_pnl_source": ("unavailable_trades_csv_reconciliation"
                    if csv_reconciliation_invalid or not identity_valid else
                    "conservative_min_realized_mt5_and_trades_csv_plus_floating" if csv_realized is not None else
                    pnl_source),
                "trades_csv_realized_pnl": csv_realized, "trades_csv_pnl_rows": len(csv_values),
                "trades_csv_invalid_pnl": csv_invalid, "trades_csv_timestamp_invalid": csv_timestamp_invalid,
                "csv_pnl_conservative_adjustment": csv_pnl_adjusted,
                "broker_only_realized_pnl": broker_only_realized,
                "trades_csv_broker_day_rows": len(broker_day_rows),
                "trades_csv_reconciliation_window_available": broker_start is not None and broker_end is not None,
                "broker_day_window_invalid": broker_day_window_invalid,
                "risk_data_complete": risk_data_complete,
                "account_login_expected": self.profile.account_login,
                "account_login": observed_login_raw, "account_identity_match": account_identity_match,
                "currency": self.profile.currency,
                "balance": account_balance, "equity": account_equity,
                "mt5_positions": position_rows,
                "allowed_symbols": list(self.profile.allowed_symbols),
                "account_active": self.profile.active, "account_mode": self.profile.mode,
                "live_trading_enabled": self.live_enabled,
                "daily_loss_limit": daily_limit,
                "drawdown_limit": drawdown_limit,
                "max_risk_per_trade": self.profile.max_risk_per_trade,
                "shield_limits": {"max_risk_per_trade": self.profile.max_risk_per_trade,
                                  "daily_loss_limit": daily_limit,
                                  "max_drawdown_loss": drawdown_limit,
                                  "max_positions": self.profile.max_positions,
                                  "max_trades_per_window": self.profile.max_trades_per_window},
                "daily_loss_remaining": daily_remaining,
                "operator_equity_floor_remaining": operator_remaining,
                "drawdown": drawdown,
                "kill_switch": (not risk_data_complete or drawdown is None or drawdown >= drawdown_limit or
                                daily_remaining is None or daily_remaining <= 0),
                "recent_trades": todays[-20:]}

    def log_session_review(self, notes: str) -> dict:
        path = self.state_dir / "learning.md"
        with path.open("a", encoding="utf-8") as f:
            f.write(f"\n## {self.clock().isoformat()}\n\n{notes.strip()}\n")
        return {"saved": True, "path": str(path)}

def _live_profile() -> AccountProfile | None:
    if not LIVE_TRADING_ENABLED:
        return None
    account_id = os.getenv("FUND_ACCOUNT_ID", "default")
    profile = AccountProfile.from_toml(ACCOUNTS_FILE, account_id)
    if (account_id != "headway_contest" or profile.account_login != 201145482 or
            profile.account_type != "contest" or profile.server != "Headway-Real" or
            profile.currency != "USD" or profile.balance != 60.31 or profile.leverage != 500 or
            profile.broker_timezone != "Etc/GMT-2"):
        raise RuntimeError("live trading requires the verified Headway contest profile for account 201145482")
    return profile


LIVE_PROFILE = _live_profile()
mt5_bridge = MT5Bridge(enabled=LIVE_TRADING_ENABLED, terminal_path=os.getenv("MT5_TERMINAL_PATH"),
                       login=int(os.environ["MT5_LOGIN"]) if os.getenv("MT5_LOGIN") else None,
                       password=os.getenv("MT5_PASSWORD"), server=os.getenv("MT5_SERVER"),
                       expected_login=LIVE_PROFILE.account_login if LIVE_PROFILE else None,
                       expected_server=(LIVE_PROFILE.expected_server or LIVE_PROFILE.server) if LIVE_PROFILE else None,
                       expected_account_type=LIVE_PROFILE.account_type if LIVE_PROFILE else None,
                       allowed_symbols=LIVE_PROFILE.allowed_symbols if LIVE_PROFILE else None,
                       max_risk_per_trade=LIVE_PROFILE.max_risk_per_trade if LIVE_PROFILE else None)
service = FundService(profile=LIVE_PROFILE, mt5_bridge=mt5_bridge)
LIVE_VERIFICATION = service.verify_live_setup() if LIVE_TRADING_ENABLED else None
try:
    from fastmcp import FastMCP
    mcp = FastMCP("phantom-fund")
    @mcp.tool()
    def scan_active_windows() -> list[dict]: return service.scan_active_windows()
    @mcp.tool()
    def scan_account_windows(account_id: str) -> list[dict]: return service.scan_for_account(account_id)
    @mcp.tool()
    def scan_all_account_windows() -> dict[str, list[dict]]: return service.scan_all_accounts()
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
