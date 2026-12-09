from datetime import datetime, timezone
from typing import Any, cast
from phantom_fund.bridge.scan_provider import MT5ScanProvider, deals_in_broker_day, realized_pnl_from_deals
from phantom_fund.quant.exporter import MT5Exporter


class FakeExporter:
    _mt5 = None
    _mcp_connected = True

    def __init__(self, *, history, daily_pnl: float | None = 0.0):
        self.history = history
        self.daily_pnl = daily_pnl
        self.calls = []

    def connect(self):
        return True

    def account_status(self):
        # The account summary is stale: the manual loss is absent here.
        return {
            "risk_data_complete": True,
            "equity": 41.31,
            "balance": 41.31,
            "account_login": 201145482,
            "open_positions": 0,
            "mt5_positions": [],
            "daily_pnl": self.daily_pnl,
            "account_data_complete": True,
            "positions_data_complete": True,
        }

    def history_deals(self, start, end):
        self.calls.append((start, end))
        return self.history


def test_remote_scan_uses_broker_day_mt5_deals_over_stale_summary(monkeypatch, tmp_path):
    now = datetime(2026, 12, 8, 20, 0, tzinfo=timezone.utc)
    deal = {
        "type": "buy",
        "profit": -19.0,
        "commission": 0.0,
        "swap": 0.0,
        "fee": 0.0,
        "time": int(now.timestamp()) - 1,
    }
    prior_day_deal = {**deal, "profit": -100.0,
                       "time": int(datetime(2026, 12, 7, 23, 59, tzinfo=timezone.utc).timestamp())}
    exporter = FakeExporter(history=[deal, prior_day_deal])
    provider = MT5ScanProvider(exporter=cast(Any, exporter), baseline_equity=60.31, broker_timezone="UTC")
    monkeypatch.setenv("FUND_STATE_DIR", str(tmp_path))
    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now
    monkeypatch.setattr("phantom_fund.bridge.scan_provider.datetime", FrozenDateTime)

    status = provider.portfolio_status()

    assert status["daily_realized_pnl"] == -19.0
    assert status["daily_pnl"] == -19.0
    assert status["daily_pnl_source"] == "mt5_history_deals"
    assert status["pnl_complete"] is True
    assert status["risk_data_complete"] is True
    assert len(exporter.calls) == 1
    assert exporter.calls[0][0] == datetime(2026, 12, 8, 0, 0, tzinfo=timezone.utc)


def test_remote_scan_derives_daily_pnl_when_summary_omits_it(monkeypatch, tmp_path):
    now = datetime(2026, 12, 8, 20, 0, tzinfo=timezone.utc)
    exporter = FakeExporter(history=[{"type": "buy", "profit": -19.0,
                                      "time": int(now.timestamp()) - 1}], daily_pnl=None)
    provider = MT5ScanProvider(exporter=cast(Any, exporter), broker_timezone="UTC")
    monkeypatch.setenv("FUND_STATE_DIR", str(tmp_path))

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr("phantom_fund.bridge.scan_provider.datetime", FrozenDateTime)
    status = provider.portfolio_status()

    assert status["daily_realized_pnl"] == -19.0
    assert status["daily_pnl"] == -19.0
    assert status["risk_data_complete"] is True


def test_provider_fails_closed_without_history_or_broker_day_zone(monkeypatch, tmp_path):
    now = datetime(2026, 12, 8, 20, 0, tzinfo=timezone.utc)
    exporter = FakeExporter(history=None)
    provider = MT5ScanProvider(exporter=cast(Any, exporter), baseline_equity=60.31)
    monkeypatch.setenv("FUND_STATE_DIR", str(tmp_path))
    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now
    monkeypatch.setattr("phantom_fund.bridge.scan_provider.datetime", FrozenDateTime)

    status = provider.portfolio_status()

    assert status["risk_data_complete"] is False
    assert status["daily_pnl"] is None
    assert exporter.calls == []


def test_unknown_numeric_deal_type_fails_closed():
    assert realized_pnl_from_deals([{"type": 99, "profit": -12.0}]) is None


def test_broker_day_filter_includes_start_but_excludes_end():
    start = datetime(2026, 12, 8, 0, tzinfo=timezone.utc)
    end = datetime(2026, 12, 9, 0, tzinfo=timezone.utc)
    deals = [
        {"id": "start", "time": int(start.timestamp()), "profit": -2.0},
        {"id": "end", "time": int(end.timestamp()), "profit": -3.0},
    ]
    filtered = deals_in_broker_day(deals, start, end)
    assert filtered is not None
    assert [deal["id"] for deal in filtered] == ["start"]


def test_broker_day_filter_rejects_numeric_timestamp_strings():
    start = datetime(2024, 12, 8, 0, tzinfo=timezone.utc)
    end = datetime(2024, 12, 9, 0, tzinfo=timezone.utc)

    assert deals_in_broker_day([{"time": "1733616000", "type": "buy", "profit": -1}], start, end) is None


def test_offline_export_fixture_cannot_be_used_as_risk_history():
    exporter = MT5Exporter(mock_data={"history_deals": [{"type": "buy", "time": 1, "profit": -50.0}]})
    start = datetime(2026, 12, 8, 0, tzinfo=timezone.utc)
    end = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)
    assert exporter.history_deals(start, end) is None
