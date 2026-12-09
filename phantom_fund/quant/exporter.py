"""MT5 export adapter with deterministic offline fixture fallback."""
from __future__ import annotations
import csv
import os
from pathlib import Path
from typing import Any
from ..time_utils import parse_timestamp

TIMEFRAMES = ("M5", "M15", "H1", "H4", "D1")


class MT5Exporter:
    def __init__(self, terminal_path: str | None = None, mock_data: dict[str, list[dict[str, Any]]] | None = None, mcp_client=None):
        self.terminal_path, self.mock_data = terminal_path, mock_data or {}
        self._mt5 = None
        self.mcp_client = mcp_client
        self._mcp_connected = False

    def connect(self) -> bool:
        if os.getenv("MT5_DATA_MODE", "auto").strip().lower() != "http":
            try:
                import MetaTrader5 as mt5  # type: ignore
                initialized = mt5.initialize(path=self.terminal_path) if self.terminal_path else mt5.initialize()
                if initialized:
                    self._mt5 = mt5
                    return True
            except (ImportError, OSError, RuntimeError):
                pass
        if self.mcp_client is not None:
            try:
                self._mcp_connected = bool(self.mcp_client.connect())
            except (OSError, RuntimeError, ConnectionError):
                self._mcp_connected = False
            return self._mcp_connected
        return False

    def bars(self, symbol: str, timeframe: str, count: int = 5000) -> list[dict[str, Any]]:
        if timeframe not in TIMEFRAMES:
            raise ValueError(f"unsupported timeframe: {timeframe}")
        if self._mt5 is None:
            if self._mcp_connected:
                return self.mcp_client.bars(symbol, timeframe, count)
            return list(self.mock_data.get(f"{symbol}:{timeframe}", []))[-count:]
        tf = getattr(self._mt5, f"TIMEFRAME_{timeframe}")
        rows = self._mt5.copy_rates_from_pos(symbol, tf, 0, count)
        if rows is None: return []
        fields = getattr(getattr(rows, "dtype", None), "names", None)
        if fields:
            return [{name: row[name].item() if hasattr(row[name], "item") else row[name] for name in fields} for row in rows]
        return [dict(x) for x in rows]

    def contract(self, symbol: str) -> dict[str, float] | None:
        if self._mt5 is None and self._mcp_connected:
            return self.mcp_client.contract(symbol)
        if self._mt5 is None:
            return self.mock_data.get(f"{symbol}:contract")
        info = self._mt5.symbol_info(symbol)
        if info is None:
            return None
        tick = self._mt5.symbol_info_tick(symbol)
        return {"tick_size": float(info.trade_tick_size), "tick_value": float(info.trade_tick_value),
                "contract_size": float(info.trade_contract_size), "volume_min": float(info.volume_min),
                "volume_step": float(info.volume_step), "volume_max": float(getattr(info, "volume_max", 0)),
                "spread": float(tick.ask-tick.bid) if tick else 0.0}

    def current_price(self, symbol: str) -> float | None:
        if self._mt5 is not None:
            tick = self._mt5.symbol_info_tick(symbol)
            return (float(tick.bid)+float(tick.ask))/2 if tick else None
        if self._mcp_connected:
            return self.mcp_client.current_price(symbol)
        return None

    def account_status(self) -> dict:
        if self._mt5 is not None:
            info = self._mt5.account_info()
            if info is None: return {}
            positions, orders = self._mt5.positions_get() or [], self._mt5.orders_get() or []
            return {"balance": float(info.balance), "equity": float(info.equity), "account_login": int(info.login),
                    "server": str(info.server), "currency": str(info.currency), "leverage": int(info.leverage),
                    "trade_mode": int(info.trade_mode), "account_name": str(info.name),
                    "open_positions": len(positions)+len(orders), "mt5_positions": [p._asdict() for p in positions]}
        if self._mcp_connected:
            return self.mcp_client.account_status()
        return {}

    def history_deals(self, start, end):
        """Return broker deals for the supplied broker-day interval, or None on unavailable data."""
        if self._mt5 is not None:
            deals = self._mt5.history_deals_get(start, end)
            return None if deals is None else list(deals)
        if self._mcp_connected:
            return self.mcp_client.history_deals(start, end) if self.mcp_client is not None else None
        # Offline fixtures must never masquerade as authoritative risk telemetry.
        return None

    def export(self, symbol: str, output_dir: str | Path, count: int = 5000) -> dict[str, Path]:
        target = Path(output_dir); target.mkdir(parents=True, exist_ok=True)
        result = {}
        for tf in TIMEFRAMES:
            rows = self.bars(symbol, tf, count)
            path = target / f"{symbol}_{tf}.csv"
            if rows:
                exported_rows = []
                for source in rows:
                    row = dict(source)
                    if "time" in row:
                        row["time"] = parse_timestamp(row["time"], allow_epoch=True).isoformat()
                    exported_rows.append(row)
                with path.open("w", newline="", encoding="utf-8") as f:
                    writer = csv.DictWriter(f, fieldnames=list(exported_rows[0])); writer.writeheader(); writer.writerows(exported_rows)
            result[tf] = path
        spec = self.contract(symbol)
        if spec:
            path = target / f"{symbol}_contract.csv"
            with path.open("w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=list(spec)); writer.writeheader(); writer.writerow(spec)
            result["contract"] = path
        return result

    def close(self) -> None:
        if self._mt5:
            self._mt5.shutdown(); self._mt5 = None
        if self.mcp_client is not None:
            self.mcp_client.close()
        self._mcp_connected = False
