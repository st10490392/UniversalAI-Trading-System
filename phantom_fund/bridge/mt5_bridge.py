"""Headway MT5 execution adapter. It refuses to initialize unless explicitly enabled."""
from __future__ import annotations

class MT5Bridge:
    def __init__(self, *, enabled: bool = False, terminal_path: str | None = None, login: int | None = None,
                 password: str | None = None, server: str | None = None):
        self.enabled, self.terminal_path = enabled, terminal_path
        self.login, self.password, self.server = login, password, server
        self.mt5 = None

    def connect(self) -> bool:
        if not self.enabled: return False
        try:
            import MetaTrader5 as mt5
        except ImportError:
            return False
        kwargs = {k:v for k,v in {"path": self.terminal_path, "login": self.login, "password": self.password,
                                  "server": self.server}.items() if v is not None}
        if not mt5.initialize(**kwargs): return False
        self.mt5 = mt5
        return True

    def place_bracket(self, signal: dict, lot_size: float, comment: str = "phantom-fund"):
        if not self.enabled: raise RuntimeError("live MT5 bridge is disabled")
        if self.mt5 is None and not self.connect(): raise RuntimeError("live MT5 bridge could not connect")
        side = signal["side"]
        order_type = self.mt5.ORDER_TYPE_BUY_LIMIT if side == "long" else self.mt5.ORDER_TYPE_SELL_LIMIT
        order = {"action": self.mt5.TRADE_ACTION_PENDING, "symbol": signal["broker_symbol"], "volume": lot_size,
                 "type": order_type, "price": signal["entry"], "sl": signal["stop_loss"], "tp": signal["take_profit"],
                 "deviation": 10, "magic": 730021, "comment": comment,
                 "type_time": self.mt5.ORDER_TIME_GTC, "type_filling": self.mt5.ORDER_FILLING_RETURN}
        result = self.mt5.order_send(order)
        if result is None or result.retcode not in (self.mt5.TRADE_RETCODE_DONE, self.mt5.TRADE_RETCODE_PLACED):
            raise RuntimeError(f"MT5 order rejected: {getattr(result, 'comment', 'no result')}")
        return {"ticket": int(result.order), "retcode": int(result.retcode)}

    def close(self):
        if self.mt5 is not None: self.mt5.shutdown(); self.mt5 = None
