"""Headway MT5 execution adapter. It refuses to initialize unless explicitly enabled."""
from __future__ import annotations
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
import math
from ..shield import NY, SAST, active_window
from ..time_utils import parse_aware_iso8601

class MT5Bridge:
    def __init__(self, *, enabled: bool = False, terminal_path: str | None = None, login: int | None = None,
                 password: str | None = None, server: str | None = None, expected_login: int | None = None,
                 expected_server: str | None = None, expected_account_type: str | None = None,
                 allowed_symbols: tuple[str, ...] | None = None, max_risk_per_trade: float | None = None,
                 max_spread_risk_fraction: float = 0.10):
        self.enabled, self.terminal_path = enabled, terminal_path
        self.login, self.password, self.server = login, password, server
        self.expected_login, self.expected_server = expected_login, expected_server
        self.expected_account_type = expected_account_type
        self.profile_live_allowed = expected_account_type != "demo"
        self.allowed_symbols = tuple(allowed_symbols) if allowed_symbols is not None else None
        self.max_risk_per_trade = max_risk_per_trade
        self.max_spread_risk_fraction = max_spread_risk_fraction
        self.clock = lambda: datetime.now(timezone.utc)
        self.mt5 = None

    @classmethod
    def for_profile(cls, profile, **kwargs):
        """Bind a connector's account/server/mode checks to one loaded profile."""
        expected_server = profile.expected_server or profile.server
        kwargs.update({
            "expected_login": profile.account_login,
            "expected_server": expected_server,
            "expected_account_type": profile.account_type,
            "allowed_symbols": profile.allowed_symbols,
            "max_risk_per_trade": profile.max_risk_per_trade,
        })
        kwargs.setdefault("server", expected_server)
        bridge = cls(**kwargs)
        bridge.profile_live_allowed = profile.mode == "live" and profile.live_trading_enabled is True
        return bridge

    def _account_matches(self, mt5) -> bool:
        try:
            info = mt5.account_info()
        except Exception:
            return False
        try:
            if info is None:
                return False
            if self.expected_login is None:
                if self.expected_account_type != "demo":
                    return False
            elif int(info.login) != self.expected_login:
                return False
        except (AttributeError, TypeError, ValueError, OverflowError):
            return False
        try:
            if self.expected_server and str(info.server) != self.expected_server:
                return False
            if self.expected_account_type == "contest":
                contest_mode = getattr(mt5, "ACCOUNT_TRADE_MODE_CONTEST", None)
                if contest_mode is None or int(info.trade_mode) != int(contest_mode):
                    return False
            elif self.expected_account_type == "demo":
                demo_mode = getattr(mt5, "ACCOUNT_TRADE_MODE_DEMO", None)
                if (self.expected_server != "Deriv-Demo" or demo_mode is None or
                        int(info.trade_mode) != int(demo_mode)):
                    return False
        except (AttributeError, TypeError, ValueError, OverflowError):
            return False
        return True

    def connect(self) -> bool:
        if not self.enabled: return False
        try:
            import MetaTrader5 as mt5
        except ImportError:
            return False
        kwargs = {k:v for k,v in {"path": self.terminal_path, "login": self.login, "password": self.password,
                                  "server": self.server}.items() if v is not None}
        if not mt5.initialize(**kwargs): return False
        if not self._account_matches(mt5):
            mt5.shutdown()
            return False
        self.mt5 = mt5
        return True

    def place_bracket(self, signal: dict, lot_size: float, comment: str = "phantom-fund"):
        if not self.enabled: raise RuntimeError("live MT5 bridge is disabled")
        if not self.profile_live_allowed: raise PermissionError("account_live_disabled")
        if self.mt5 is None and not self.connect(): raise RuntimeError("live MT5 bridge could not connect")
        if not self._account_matches(self.mt5):
            raise PermissionError("active MT5 account no longer matches the verified contest account")
        symbol = str(signal.get("broker_symbol", ""))
        if not symbol or (self.allowed_symbols is not None and signal.get("symbol") not in self.allowed_symbols):
            raise PermissionError("symbol_not_allowed_for_account")
        if self.allowed_symbols is not None and symbol != signal.get("symbol"):
            raise PermissionError("broker_symbol_mismatch")
        if self.allowed_symbols is not None:
            positions, orders = self.mt5.positions_get(), self.mt5.orders_get()
            if positions is None or orders is None:
                raise PermissionError("position_state_unavailable")
            if len(positions) + len(orders) >= 1:
                raise PermissionError("position_limit")
        side = signal["side"]
        if side not in ("long", "short"):
            raise PermissionError("invalid_order_side")
        now = self.clock()
        try:
            expiry = parse_aware_iso8601(signal.get("expires_at", ""))
            created_at = parse_aware_iso8601(signal.get("created_at", ""))
        except (TypeError, ValueError):
            raise PermissionError("signal_expired") from None
        if (expiry <= now or created_at > now or expiry <= created_at or
                expiry - created_at > timedelta(minutes=15)):
            raise PermissionError("signal_expired")
        window = active_window(now)
        if now.astimezone(SAST).weekday() >= 5 or not window or signal.get("window") != window:
            raise PermissionError("session_window_closed")
        zone, end = (SAST, time(12)) if window == "london" else (NY, time(11))
        expiry = min(expiry, datetime.combine(now.astimezone(zone).date(), end, zone))
        numeric = [signal.get(key) for key in ("entry", "stop_loss", "take_profit")] + [lot_size]
        if any(not isinstance(value, (int, float)) or isinstance(value, bool) or
               not math.isfinite(value) or value <= 0 for value in numeric):
            raise PermissionError("invalid_order_values")
        spec = self.mt5.symbol_info(symbol)
        if spec is None or float(spec.trade_tick_size) <= 0 or float(spec.trade_tick_value) <= 0:
            raise PermissionError("unverified_live_contract_spec")
        volume_min, volume_step = float(spec.volume_min), float(spec.volume_step)
        volume_max = float(getattr(spec, "volume_max", lot_size))
        volume_units = float(lot_size) / volume_step if volume_step > 0 else -1
        if (lot_size < volume_min or lot_size > volume_max or volume_units < 0 or
                abs(volume_units - round(volume_units)) > 1e-8):
            raise PermissionError("invalid_order_volume_step")
        if self.max_risk_per_trade is not None:
            distance = abs(Decimal(str(signal["entry"])) - Decimal(str(signal["stop_loss"])))
            risk_cash = distance / Decimal(str(spec.trade_tick_size)) * Decimal(str(spec.trade_tick_value)) * Decimal(str(lot_size))
            if risk_cash > Decimal(str(self.max_risk_per_trade)):
                raise PermissionError("max_risk_per_trade_exceeded")
        entry, stop, target = float(signal["entry"]), float(signal["stop_loss"]), float(signal["take_profit"])
        risk = abs(entry - stop)
        reward = target - entry if target > entry else entry - target
        if risk <= 0 or abs(reward - 2 * risk) > max(1e-9, float(spec.trade_tick_size) * 0.5):
            raise PermissionError("hard_2R_bracket_required")
        if not ((stop < entry < target) if side == "long" else (target < entry < stop)):
            raise PermissionError("invalid_directional_bracket")
        quote = self.mt5.symbol_info_tick(symbol)
        bid, ask = float(getattr(quote, "bid", 0)), float(getattr(quote, "ask", 0))
        stamp = float(getattr(quote, "time_msc", 0)) / 1000
        if not stamp:
            stamp = float(getattr(quote, "time", 0))
        if (not all(math.isfinite(value) for value in (bid, ask, stamp)) or
            bid <= 0 or ask < bid or not -5 <= now.timestamp() - stamp <= 30):
            raise PermissionError("stale_or_invalid_quote")
        if ask - bid > risk * self.max_spread_risk_fraction:
            raise PermissionError("spread_exceeds_risk_limit")
        if (side == "long" and entry >= ask) or (side == "short" and entry <= bid):
            raise PermissionError("pending_entry_crossed_market")
        order_type = self.mt5.ORDER_TYPE_BUY_LIMIT if side == "long" else self.mt5.ORDER_TYPE_SELL_LIMIT
        order = {"action": self.mt5.TRADE_ACTION_PENDING, "symbol": signal["broker_symbol"], "volume": lot_size,
                 "type": order_type, "price": entry, "sl": stop, "tp": target,
                 "deviation": 10, "magic": 730021, "comment": comment,
                 "type_time": self.mt5.ORDER_TIME_SPECIFIED, "expiration": int(expiry.timestamp()),
                 "type_filling": self.mt5.ORDER_FILLING_RETURN}
        check = self.mt5.order_check(order)
        if check is None or check.retcode != 0:
            raise PermissionError("order_check_failed")
        result = self.mt5.order_send(order)
        if result is None or result.retcode not in (self.mt5.TRADE_RETCODE_DONE, self.mt5.TRADE_RETCODE_PLACED):
            raise RuntimeError(f"MT5 order rejected: {getattr(result, 'comment', 'no result')}")
        return {"ticket": int(result.order), "retcode": int(result.retcode)}

    def close(self):
        if self.mt5 is not None: self.mt5.shutdown(); self.mt5 = None
