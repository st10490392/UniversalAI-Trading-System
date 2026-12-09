import io
import json
import sys
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

from phantom_fund.bridge.mt5_mcp_client import MT5MCPClient


class Response(io.BytesIO):
    def __init__(self, payload, headers=None):
        super().__init__(json.dumps(payload).encode() if payload is not None else b"")
        self.headers = headers or {"Content-Type": "application/json"}


def test_http_mcp_initializes_auth_discovers_tools_and_fetches_mt5_data():
    observed = []
    tools = [{"name": "get_bars"}, {"name": "get_symbol_spec"}, {"name": "get_tick"},
             {"name": "get_account_info"}, {"name": "history_deals_get"}]

    def opener(request, timeout):
        body = json.loads(request.data)
        observed.append((body, request.get_header("Authorization"), request.get_header("Mcp-session-id")))
        method = body["method"]
        if method == "initialize":
            return Response({"jsonrpc": "2.0", "id": body["id"], "result": {"capabilities": {}}}, {"Content-Type": "application/json", "Mcp-Session-Id": "session-1"})
        if method == "notifications/initialized":
            return Response(None)
        if method == "tools/list":
            return Response({"jsonrpc": "2.0", "id": body["id"], "result": {"tools": tools}})
        name = body["params"]["name"]
        values = {
            "get_bars": {"bars": [{"time": 1, "open": 1.0, "high": 1.1, "low": .9, "close": 1.05}]},
            "get_symbol_spec": {"spec": {"tick_size": .01, "tick_value": 1, "trade_contract_size": 100,
                "volume_min": .01, "volume_step": .01, "spread": .02}},
            "get_tick": {"bid": 1.0, "ask": 1.02},
            "get_account_info": {"account": {"balance": 5000, "equity": 5010, "daily_pnl": 5,
                "account_login": 42, "positions": [], "orders": []}},
            "history_deals_get": {"deals": [{"type": "buy", "profit": -19, "commission": 0, "swap": 0}]},
        }
        return Response({"jsonrpc": "2.0", "id": body["id"], "result": {"structuredContent": values[name]}})

    client = MT5MCPClient(mode="http", token="secret", opener=opener)
    assert client.connect()
    assert client.transport == "http"
    assert client.bars("EURUSD", "M5", 2)[0]["close"] == 1.05
    spec = client.contract("EURUSD")
    assert spec["contract_size"] == 100
    assert client.current_price("EURUSD") == 1.01
    account = client.account_status()
    assert account["equity"] == 5010
    assert account["daily_pnl_source"] == "account_summary"
    assert account["pnl_complete"] is False and account["risk_data_complete"] is False
    start = datetime(2026, 12, 8, 0, tzinfo=timezone.utc)
    end = datetime(2026, 12, 8, 20, tzinfo=timezone.utc)
    assert client.history_deals(start, end)[0]["profit"] == -19
    history_call = next(body for body, _, _ in observed
                        if body.get("method") == "tools/call" and
                        body.get("params", {}).get("name") == "history_deals_get")
    assert history_call["params"]["arguments"]["from"] == start.isoformat()
    assert all(token == "Bearer secret" for _, token, _ in observed)
    assert observed[1][2] == "session-1"


def test_native_windows_mt5_transport(monkeypatch):
    fake = SimpleNamespace(
        initialize=lambda **kwargs: True, shutdown=lambda: None, TIMEFRAME_M5=5,
        copy_rates_from_pos=lambda symbol, timeframe, start, count: [{"time": 1, "open": 1.0, "high": 1.1, "low": .9, "close": 1.0}],
        symbol_info=lambda symbol: SimpleNamespace(trade_tick_size=.01, trade_tick_value=1,
            trade_contract_size=100, volume_min=.01, volume_step=.01),
        symbol_info_tick=lambda symbol: SimpleNamespace(bid=1.0, ask=1.02),
        account_info=lambda: SimpleNamespace(balance=5000, equity=5010, login=42),
        positions_get=lambda: [], orders_get=lambda: [])
    monkeypatch.setitem(sys.modules, "MetaTrader5", fake)
    client = MT5MCPClient(mode="local")
    assert client.connect() and client.transport == "local"
    assert client.bars("EURUSD", "M5")[0]["close"] == 1.0
    assert client.contract("EURUSD")["tick_size"] == .01
    assert client.current_price("EURUSD") == 1.01
    assert client.account_status()["equity"] == 5010
    client.close()
