"""MT5 export adapter with deterministic offline fixture fallback."""
from __future__ import annotations
import csv
from pathlib import Path
from typing import Any

TIMEFRAMES = ("M5", "M15", "H1", "H4", "D1")


class MT5Exporter:
    def __init__(self, terminal_path: str | None = None, mock_data: dict[str, list[dict[str, Any]]] | None = None):
        self.terminal_path, self.mock_data = terminal_path, mock_data or {}
        self._mt5 = None

    def connect(self) -> bool:
        try:
            import MetaTrader5 as mt5  # type: ignore
            initialized = mt5.initialize(path=self.terminal_path) if self.terminal_path else mt5.initialize()
            if not initialized:
                return False
            self._mt5 = mt5
            return True
        except (ImportError, OSError):
            return False

    def bars(self, symbol: str, timeframe: str, count: int = 5000) -> list[dict[str, Any]]:
        if timeframe not in TIMEFRAMES:
            raise ValueError(f"unsupported timeframe: {timeframe}")
        if self._mt5 is None:
            return list(self.mock_data.get(f"{symbol}:{timeframe}", []))[-count:]
        tf = getattr(self._mt5, f"TIMEFRAME_{timeframe}")
        rows = self._mt5.copy_rates_from_pos(symbol, tf, 0, count)
        if rows is None: return []
        fields = getattr(getattr(rows, "dtype", None), "names", None)
        if fields:
            return [{name: row[name].item() if hasattr(row[name], "item") else row[name] for name in fields} for row in rows]
        return [dict(x) for x in rows]

    def contract(self, symbol: str) -> dict[str, float] | None:
        if self._mt5 is None:
            return self.mock_data.get(f"{symbol}:contract")
        info = self._mt5.symbol_info(symbol)
        if info is None:
            return None
        tick = self._mt5.symbol_info_tick(symbol)
        return {"tick_size": float(info.trade_tick_size), "tick_value": float(info.trade_tick_value),
                "contract_size": float(info.trade_contract_size), "volume_min": float(info.volume_min),
                "volume_step": float(info.volume_step), "spread": float(tick.ask-tick.bid) if tick else 0.0}

    def export(self, symbol: str, output_dir: str | Path, count: int = 5000) -> dict[str, Path]:
        target = Path(output_dir); target.mkdir(parents=True, exist_ok=True)
        result = {}
        for tf in TIMEFRAMES:
            rows = self.bars(symbol, tf, count)
            path = target / f"{symbol}_{tf}.csv"
            if rows:
                with path.open("w", newline="", encoding="utf-8") as f:
                    writer = csv.DictWriter(f, fieldnames=list(rows[0])); writer.writeheader(); writer.writerows(rows)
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
