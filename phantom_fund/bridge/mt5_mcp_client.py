"""Dual-mode Headway MT5 client: native Windows API or Streamable HTTP MCP."""
from __future__ import annotations

import json
import os
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


class MT5MCPClient:
    """MT5 data client with local-first or HTTP-first transport.

    The HTTP mode speaks MCP Streamable HTTP JSON-RPC and discovers tool names
    at runtime. It expects the Headway MCP server to expose tools for rates,
    symbol specifications, current quotes, and account information.
    """

    def __init__(self, *, mode: str = "auto", endpoint: str = "http://127.0.0.1:22346/mcp",
                 token: str | None = None, terminal_path: str | None = None,
                 timeout: float = 10.0, opener=urlopen):
        if mode not in ("auto", "local", "http"):
            raise ValueError("mode must be auto, local, or http")
        self.mode, self.endpoint, self.token = mode, endpoint, token
        self.terminal_path, self.timeout, self.opener = terminal_path, timeout, opener
        self._mt5 = None
        self._session_id: str | None = None
        self._request_id = 0
        self._tools: list[dict] = []
        self.transport: str | None = None
        self._protocol_version = "2025-03-26"

    @classmethod
    def from_env(cls) -> "MT5MCPClient":
        return cls(mode=os.getenv("MT5_DATA_MODE", "auto"),
                   endpoint=os.getenv("MT5_MCP_URL", "http://127.0.0.1:22346/mcp"),
                   token=os.getenv("MT5_MCP_TOKEN"), terminal_path=os.getenv("MT5_TERMINAL_PATH"))

    def connect(self) -> bool:
        if self.mode in ("auto", "local") and self._connect_local():
            return True
        if self.mode == "local":
            return False
        return self._connect_http()

    def _connect_local(self) -> bool:
        try:
            import MetaTrader5 as mt5  # type: ignore
            ok = mt5.initialize(path=self.terminal_path) if self.terminal_path else mt5.initialize()
            if ok:
                self._mt5, self.transport = mt5, "local"
                return True
        except (ImportError, OSError, RuntimeError):
            pass
        return False

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        if self.transport == "http" and self._session_id:
            headers["MCP-Protocol-Version"] = self._protocol_version
        return headers

    @staticmethod
    def _decode_response(raw: bytes, content_type: str) -> dict | None:
        text = raw.decode("utf-8", errors="replace").strip()
        if not text:
            return None
        if "text/event-stream" in content_type:
            data = [line[5:].strip() for line in text.splitlines() if line.startswith("data:")]
            text = data[-1] if data else ""
        if not text:
            return None
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"MT5 MCP returned invalid JSON: {text[:200]}") from exc

    def _post(self, payload: dict) -> dict | None:
        request = Request(self.endpoint, data=json.dumps(payload).encode("utf-8"),
                          headers=self._headers(), method="POST")
        try:
            response = self.opener(request, timeout=self.timeout)
            try:
                if hasattr(response, "headers"):
                    session = response.headers.get("Mcp-Session-Id")
                    if session: self._session_id = session
                    content_type = response.headers.get("Content-Type", "application/json")
                else:
                    content_type = "application/json"
                return self._decode_response(response.read(), content_type)
            finally:
                close = getattr(response, "close", None)
                if close: close()
        except HTTPError as exc:
            message = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"MT5 MCP HTTP {exc.code}: {message[:300]}") from exc
        except URLError as exc:
            raise ConnectionError(f"cannot reach Headway MT5 MCP at {self.endpoint}: {exc}") from exc

    def _connect_http(self) -> bool:
        if not self.token:
            return False
        self.transport = "http"
        response = None
        for version in ("2025-11-25", "2025-06-18", "2025-03-26"):
            self._protocol_version = version
            self._request_id += 1
            try:
                response = self._post({"jsonrpc": "2.0", "id": self._request_id, "method": "initialize",
                    "params": {"protocolVersion": version, "capabilities": {},
                               "clientInfo": {"name": "phantom-fund", "version": "0.1.0"}}})
            except RuntimeError:
                continue
            if response and "error" not in response:
                self._protocol_version = response.get("result", {}).get("protocolVersion", version)
                break
        if not response or "error" in response:
            self.transport = None
            return False
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
        listing = self._rpc("tools/list", {})
        self._tools = listing.get("tools", []) if isinstance(listing, dict) else []
        return True

    def _rpc(self, method: str, params: dict) -> Any:
        self._request_id += 1
        response = self._post({"jsonrpc": "2.0", "id": self._request_id, "method": method, "params": params})
        if response is None:
            raise RuntimeError(f"MT5 MCP gave no response to {method}")
        if "error" in response:
            error = response["error"]
            raise RuntimeError(f"MT5 MCP {method} failed: {error.get('message', error)}")
        return response.get("result", {})

    def list_tools(self) -> list[dict]:
        if self.transport != "http": raise RuntimeError("HTTP MCP transport is not connected")
        return list(self._tools)

    def call_tool(self, name: str, arguments: dict | None = None) -> Any:
        if self.transport != "http": raise RuntimeError("HTTP MCP transport is not connected")
        result = self._rpc("tools/call", {"name": name, "arguments": self._filter_arguments(name, arguments or {})})
        if not isinstance(result, dict): return result
        if result.get("isError"):
            raise RuntimeError(f"MT5 MCP tool {name} failed: {result.get('content')}")
        if "structuredContent" in result: return result["structuredContent"]
        content = result.get("content", [])
        for block in content:
            if block.get("type") == "text":
                try: return json.loads(block["text"])
                except (KeyError, json.JSONDecodeError): return block.get("text")
        return result

    def _filter_arguments(self, name: str, arguments: dict) -> dict:
        descriptor = next((x for x in self._tools if x.get("name") == name), {})
        schema = descriptor.get("inputSchema", descriptor.get("input_schema", {}))
        properties = schema.get("properties", {}) if isinstance(schema, dict) else {}
        if not properties: return arguments
        aliases = {"symbol": ("symbol", "symbol_name", "instrument"),
                   "timeframe": ("timeframe", "time_frame", "period", "interval"),
                   "count": ("count", "limit", "bars", "number_of_bars", "num_bars"),
                   "start_pos": ("start_pos", "start_position", "from_pos", "position", "offset"),
                   "from": ("from", "start", "start_time", "from_date", "date_from"),
                   "to": ("to", "end", "end_time", "to_date", "date_to")}
        result = {}
        for field in properties:
            source = next((key for canonical, names in aliases.items() if field in names
                           for key in (canonical, *names) if key in arguments), None)
            if source is not None: result[field] = arguments[source]
        return result

    def _find_tool(self, candidates: tuple[str, ...]) -> str:
        names = [str(x.get("name", "")) for x in self._tools]
        for candidate in candidates:
            exact = next((n for n in names if n.lower() == candidate), None)
            if exact: return exact
        for candidate in candidates:
            match = next((n for n in names if candidate in n.lower()), None)
            if match: return match
        raise RuntimeError(f"Headway MT5 MCP lacks a compatible tool; available tools: {', '.join(names)}")

    @staticmethod
    def _unwrap(value: Any, keys: tuple[str, ...]) -> Any:
        if isinstance(value, dict):
            for key in keys:
                if key in value: return value[key]
        return value

    def bars(self, symbol: str, timeframe: str, count: int = 500) -> list[dict]:
        if self.transport == "local":
            mt5 = self._mt5
            tf = getattr(mt5, f"TIMEFRAME_{timeframe}")
            rows = mt5.copy_rates_from_pos(symbol, tf, 0, count)
            if rows is None: return []
            names = getattr(getattr(rows, "dtype", None), "names", None)
            return [{k: (r[k].item() if hasattr(r[k], "item") else r[k]) for k in names} for r in rows] if names else [dict(x) for x in rows]
        tool = self._find_tool(("get_bars", "get_rates", "copy_rates", "historical_bars", "market_data", "ohlc", "ohlcv"))
        value = self.call_tool(tool, {"symbol": symbol, "timeframe": timeframe, "count": count, "limit": count,
                                      "start_pos": 0, "start_position": 0, "from_pos": 0, "position": 0})
        value = self._unwrap(value, ("bars", "rates", "candles", "data", "result"))
        if not isinstance(value, list): raise RuntimeError(f"unexpected bars response from {tool}")
        bars = []
        for item in value:
            if not isinstance(item, dict): continue
            row = dict(item)
            for target, aliases in {"time": ("timestamp", "datetime", "date", "time_msc"),
                                    "open": ("open_price",), "high": ("high_price",),
                                    "low": ("low_price",), "close": ("close_price",),
                                    "tick_volume": ("volume",)}.items():
                if target not in row:
                    key = next((x for x in aliases if x in row), None)
                    if key: row[target] = row[key]
            if "time" in row and isinstance(row["time"], (int, float)) and row["time"] > 10**12:
                row["time"] = row["time"] / 1000
            bars.append(row)
        return bars

    def contract(self, symbol: str) -> dict[str, float] | None:
        if self.transport == "local":
            info = self._mt5.symbol_info(symbol)
            tick = self._mt5.symbol_info_tick(symbol)
            if info is None: return None
            return {"tick_size": float(info.trade_tick_size), "tick_value": float(info.trade_tick_value),
                    "contract_size": float(info.trade_contract_size), "volume_min": float(info.volume_min),
                    "volume_step": float(info.volume_step), "volume_max": float(getattr(info, "volume_max", 0)),
                    "spread": float(tick.ask-tick.bid) if tick else 0.0}
        tool = self._find_tool(("get_symbol_spec", "symbol_spec", "symbol_info", "contract_spec", "symbol_details", "contract_details"))
        value = self.call_tool(tool, {"symbol": symbol})
        value = self._unwrap(value, ("spec", "symbol_info", "contract", "data", "result"))
        if not isinstance(value, dict): return None
        aliases = {"tick_size": ("tick_size", "trade_tick_size", "tickSize"),
                   "tick_value": ("tick_value", "trade_tick_value", "tickValue"),
                   "contract_size": ("contract_size", "trade_contract_size", "contractSize"),
                   "volume_min": ("volume_min", "volumeMin"),
                   "volume_step": ("volume_step", "volumeStep"),
                   "volume_max": ("volume_max", "volumeMax"), "spread": ("spread",)}
        result = {}
        for key, candidates in aliases.items():
            raw = next((value[k] for k in candidates if k in value), 0)
            try: result[key] = float(raw)
            except (TypeError, ValueError): result[key] = 0.0
        return result

    def current_price(self, symbol: str) -> float | None:
        if self.transport == "local":
            tick = self._mt5.symbol_info_tick(symbol)
            return (float(tick.bid) + float(tick.ask))/2 if tick else None
        tool = self._find_tool(("get_tick", "symbol_tick", "current_price", "quote"))
        value = self.call_tool(tool, {"symbol": symbol})
        value = self._unwrap(value, ("tick", "quote", "data", "result"))
        if isinstance(value, dict):
            if "price" in value: return float(value["price"])
            if "bid" in value and "ask" in value: return (float(value["bid"])+float(value["ask"]))/2
        try: return float(value)
        except (TypeError, ValueError): return None

    def account_status(self) -> dict:
        if self.transport == "local":
            info = self._mt5.account_info()
            if info is None: return {}
            positions = self._mt5.positions_get() or []
            orders = self._mt5.orders_get() or []
            return {"balance": float(info.balance), "equity": float(info.equity), "account_login": int(info.login),
                    "open_positions": len(positions)+len(orders), "mt5_positions": [p._asdict() for p in positions],
                    "daily_pnl_source": "unavailable", "pnl_complete": False, "risk_data_complete": False}
        tool = self._find_tool(("get_account_info", "account_info", "account_status", "get_equity", "account_summary"))
        value = self.call_tool(tool, {})
        value = self._unwrap(value, ("account", "account_info", "data", "result"))
        if not isinstance(value, dict): return {}
        result = dict(value)
        result["equity"] = float(result.get("equity", result.get("account_equity", 0)) or 0)
        result["balance"] = float(result.get("balance", result.get("account_balance", 0)) or 0)
        if result["equity"] <= 0 or result["balance"] <= 0:
            raise RuntimeError("Headway MCP account tool did not return positive balance and equity")
        daily = next((result[k] for k in ("daily_pnl", "daily_profit", "today_pnl", "today_profit") if k in result), None)
        if daily is None:
            descriptor = next((x for x in self._tools if any(term in str(x.get("name", "")).lower()
                               for term in ("daily_pnl", "daily_profit", "today_pnl", "today_profit"))), None)
            if descriptor:
                detail = self.call_tool(descriptor["name"], {})
                if isinstance(detail, dict):
                    daily = next((detail[k] for k in ("daily_pnl", "daily_profit", "today_pnl", "today_profit", "profit", "pnl") if k in detail), None)
                elif isinstance(detail, (int, float)):
                    daily = detail
        if daily is not None: result["daily_pnl"] = float(daily)
        positions = result.get("positions", result.get("open_positions"))
        orders = result.get("orders", result.get("pending_orders"))
        if positions is None:
            descriptor = next((x for x in self._tools if "position" in str(x.get("name", "")).lower()
                               and "history" not in str(x.get("name", "")).lower()), None)
            if descriptor:
                positions = self._unwrap(self.call_tool(descriptor["name"], {}), ("positions", "open_positions", "data", "result"))
        if orders is None:
            descriptor = next((x for x in self._tools if any(term in str(x.get("name", "")).lower()
                               for term in ("pending_order", "active_orders", "open_orders", "get_orders", "list_orders"))), None)
            if descriptor:
                orders = self._unwrap(self.call_tool(descriptor["name"], {}), ("orders", "pending_orders", "data", "result"))
        result["account_data_complete"] = bool(result["equity"] > 0 and result["balance"] > 0 and result.get("account_login"))
        result["positions_data_complete"] = positions is not None and orders is not None
        result["daily_pnl_source"] = "account_summary" if daily is not None else "unavailable"
        result["pnl_complete"] = False
        result["risk_data_complete"] = (result["account_data_complete"] and
                                        result["positions_data_complete"] and result["pnl_complete"])
        if positions is None: positions = []
        if orders is None: orders = []
        pcount = len(positions) if isinstance(positions, list) else int(positions or 0)
        ocount = len(orders) if isinstance(orders, list) else int(orders or 0)
        result["open_positions"] = pcount + ocount
        return result

    def history_deals(self, start, end):
        """Fetch MT5 history_deals_get through the discovered MCP tool for exact bounds."""
        if self.transport != "http":
            return None
        try:
            tool = self._find_tool(("history_deals_get", "history_deals", "deal_history", "trade_history"))
        except RuntimeError:
            return None
        start_utc, end_utc = start.isoformat(), end.isoformat()
        value = self.call_tool(tool, {"from": start_utc, "to": end_utc,
            "start_time": start_utc, "end_time": end_utc,
            "date_from": start_utc, "date_to": end_utc})
        value = self._unwrap(value, ("deals", "history", "trades", "data", "result"))
        return list(value) if isinstance(value, (list, tuple)) else None

    def close(self) -> None:
        if self._mt5 is not None:
            self._mt5.shutdown()
            self._mt5 = None
        self._session_id = None
        self.transport = None
