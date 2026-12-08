from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from phantom_fund.strategy.lsdf_engine import Candle, LiquidityPool, Setup, detect_setups, pending_invalidated, score_setup
from phantom_fund.shield import AccountProfile, NewsEvent, Shield, active_window, in_nyse_window, load_calendar
from phantom_fund.quant.backtest_7gates import evaluate_strategy, run_7gates
from phantom_fund.quant.exporter import MT5Exporter
from phantom_fund.mcp_server import FundService


def candle(t, o, h, l, c):
    return Candle(t, o, h, l, c)


def test_strategy_finds_sweep_displacement_fvg_and_r_levels():
    t = datetime(2026, 12, 7, 8, tzinfo=timezone.utc)
    bars = [candle(t + timedelta(minutes=5*i), 100, 100.2, 99.8, 100) for i in range(14)]
    bars += [candle(t+timedelta(minutes=70), 99.6, 100, 98.8, 99.5),
             candle(t+timedelta(minutes=75), 99.5, 102, 99.4, 102),
             candle(t+timedelta(minutes=80), 101.2, 101.7, 101, 101.5),
             candle(t+timedelta(minutes=85), 101.5, 101.8, 101.1, 101.3)]
    setups = detect_setups("EURUSD.m", bars, [LiquidityPool("PDL", 99, "low")])
    assert setups
    setup = setups[0]
    assert setup.side == "long" and setup.score >= 0
    assert setup.entry == pytest.approx((setup.fvg_low+setup.fvg_high)/2)
    assert setup.take_profit == pytest.approx(setup.entry + 2*setup.risk)
    assert pending_invalidated(setup, setup.entry + 1.5*setup.risk)
    assert pending_invalidated(setup, setup.entry, session_ended=True)


def test_score_is_clamped_and_symbol_suffix_is_supported():
    assert score_setup(cleanliness=10, displacement_atr=5, fvg_depth_atr=4, aligned_htf=5, smt=True) == 10


def test_session_windows_handle_new_york_dst():
    winter = datetime(2026, 1, 15, 15, 0, tzinfo=timezone.utc) # 10:00 EST
    summer = datetime(2026, 7, 15, 13, 45, tzinfo=timezone.utc) # 09:45 EDT
    assert in_nyse_window(winter) and in_nyse_window(summer)
    assert active_window(datetime(2026, 12, 7, 8, 0, tzinfo=timezone.utc)) == "london"


def test_configured_news_blackout_includes_cpi_and_fomc():
    events = load_calendar(Path(__file__).parents[1] / "config" / "calendar.toml")
    assert any(e.name == "CPI" and e.time.astimezone(timezone.utc).date().isoformat() == "2027-02-11" for e in events)
    assert any(e.name == "FOMC" and e.time.astimezone(timezone.utc).date().isoformat() == "2027-03-17" for e in events)


def test_shield_blocks_news_loss_and_position_stacking():
    shield = Shield(AccountProfile())
    now = datetime(2026, 12, 7, 8, 0, tzinfo=timezone.utc)
    kwargs = dict(now=now, entry=100, stop=99, take_profit=102, tick_size=.01, tick_value=1,
                  volume_min=.01, volume_step=.01, active=True)
    assert shield.evaluate(**kwargs).allowed
    assert shield.evaluate(**kwargs, open_positions=1).reason == "position_limit"
    assert shield.evaluate(**kwargs, daily_pnl=-50).reason == "daily_loss_limit"
    event = NewsEvent("CPI", now + timedelta(minutes=10))
    assert shield.evaluate(**kwargs, events=[event]).reason == "high_impact_news_blackout"


def test_headway_contest_profile_enforces_cash_caps_and_forex_allowlist(tmp_path):
    profile = AccountProfile.from_toml(Path(__file__).parents[1] / "config" / "accounts.toml", "headway_contest")
    assert profile.account_login == 201145482 and profile.currency == "USD"
    assert profile.allowed_symbols == ("EURUSD", "GBPUSD")
    shield = Shield(profile)
    now = datetime(2026, 12, 8, 8, 0, tzinfo=timezone.utc)
    kwargs = dict(now=now, entry=1.1, stop=1.099, take_profit=1.102, tick_size=.00001,
                  tick_value=1.0, volume_min=.01, volume_step=.01, active=True, live_enabled=True)
    decision = shield.evaluate(**kwargs)
    assert decision.allowed and decision.lot_size == pytest.approx(.05)
    from decimal import Decimal
    risk = abs(Decimal(str(kwargs["entry"]))-Decimal(str(kwargs["stop"]))) / Decimal(str(kwargs["tick_size"]))
    assert Decimal(str(decision.lot_size)) * risk * Decimal(str(kwargs["tick_value"])) <= Decimal("5.00")
    too_wide = {**kwargs, "stop": 1.09499, "take_profit": 1.11002}
    assert shield.evaluate(**too_wide).reason == "minimum_volume_exceeds_risk_budget"
    assert shield.evaluate(**kwargs, daily_pnl=-30.0).reason == "daily_loss_limit"
    assert shield.evaluate(**kwargs, equity=15.31).reason == "drawdown_kill_switch"
    event = NewsEvent("UK red-folder", now + timedelta(minutes=10), currency="GBP")
    assert shield.evaluate(**kwargs, events=[event]).reason == "high_impact_news_blackout"


def test_named_account_registry_loads_isolated_live_and_shadow_profiles():
    from phantom_fund.shield import AccountRegistry

    registry = AccountRegistry.from_toml(Path(__file__).parents[1] / "config" / "accounts.toml")
    headway = registry.profile("headway_contest")
    funded = registry.profile("funded_5k")

    assert headway.account_login == 201145482
    assert headway.balance == pytest.approx(60.31)
    assert headway.allowed_symbols == ("EURUSD", "GBPUSD")
    assert headway.max_risk_per_trade == pytest.approx(5.0)
    assert headway.daily_loss_limit == pytest.approx(30.0)
    assert headway.max_drawdown_loss == pytest.approx(45.0)
    assert headway.live_trading_enabled is True
    assert funded.balance == pytest.approx(5000.0)
    assert funded.risk_fraction == pytest.approx(0.0025)
    assert funded.max_risk_per_trade == pytest.approx(12.5)
    assert funded.daily_loss_limit == pytest.approx(50.0)
    assert funded.max_drawdown_loss == pytest.approx(250.0)
    assert funded.allowed_symbols == ("EURUSD", "GBPUSD", "XAUUSD", "NASDAQ-100", "DJ30", "US500")
    assert funded.live_trading_enabled is False
    assert registry.shield("headway_contest") is not registry.shield("funded_5k")


def test_shield_sizes_from_local_equity_and_remaining_loss_headroom():
    shield = Shield(AccountProfile())
    kwargs = dict(now=datetime(2026, 12, 8, 8, tzinfo=timezone.utc), entry=100,
                  stop=99, take_profit=102, tick_size=.01, tick_value=1,
                  volume_min=.01, volume_step=.01, side="long", symbol="EURUSD")
    assert shield.evaluate(**kwargs, equity=4799, peak_equity=5000).lot_size == pytest.approx(.11)
    assert shield.evaluate(**kwargs, equity=5000, daily_pnl=-48).lot_size == pytest.approx(.02)
    assert shield.evaluate(**kwargs, equity=4752, peak_equity=5000).lot_size == pytest.approx(.02)
    assert shield.evaluate(**kwargs, equity=4700).reason == "drawdown_kill_switch"
    assert shield.evaluate(**kwargs, equity=4700, peak_equity=4700).reason == "drawdown_kill_switch"


def test_shield_spread_gate_and_broker_volume_cap():
    kwargs = dict(now=datetime(2026, 12, 8, 8, tzinfo=timezone.utc), entry=100,
                  stop=99, take_profit=102, tick_size=.01, tick_value=1,
                  volume_min=.01, volume_step=.01, side="long", symbol="EURUSD")
    assert Shield().evaluate(**kwargs, spread=.1, volume_max=.025).lot_size == pytest.approx(.02)
    assert Shield().evaluate(**kwargs, spread=.10001).reason == "spread_exceeds_risk_limit"
    assert not Shield().evaluate(**kwargs, spread=float("nan")).allowed
    assert not Shield().evaluate(**kwargs, spread=-.01).allowed


@pytest.mark.parametrize("field,value", [("entry", float("nan")), ("stop", float("inf")),
    ("daily_pnl", float("nan")), ("equity", float("nan")), ("equity", 0),
    ("peak_equity", float("inf")), ("open_positions", -1), ("trades_this_window", -1),
    ("side", "invalid"), ("take_profit", -102)])
def test_shield_rejects_invalid_numeric_or_direction_inputs(field, value):
    kwargs = dict(now=datetime(2026, 12, 8, 8, tzinfo=timezone.utc), entry=100,
                  stop=99, take_profit=102, tick_size=.01, tick_value=1,
                  volume_min=.01, volume_step=.01, side="long", symbol="EURUSD")
    kwargs[field] = value
    assert not Shield().evaluate(**kwargs).allowed


def test_funded_profile_shield_enforces_symbol_live_and_peak_drawdown_limits():
    profile = AccountProfile.from_toml(Path(__file__).parents[1] / "config" / "accounts.toml", "funded_5k")
    shield = Shield(profile)
    kwargs = dict(now=datetime(2026, 12, 8, 8, 0, tzinfo=timezone.utc), entry=1.1, stop=1.0,
                  take_profit=1.3, tick_size=.01, tick_value=1.0, volume_min=.01,
                  volume_step=.01, active=True)

    allowed = shield.evaluate(**kwargs, symbol="NAS100")
    assert allowed.allowed and allowed.lot_size == pytest.approx(1.25)
    assert shield.evaluate(**kwargs, symbol="XAGUSD").reason == "symbol_not_allowed"
    assert shield.evaluate(**kwargs, symbol="EURUSD", live_enabled=True).reason == "account_live_disabled"
    assert shield.evaluate(**kwargs, symbol="EURUSD", equity=4950, peak_equity=5200).reason == "drawdown_kill_switch"


def test_account_scan_uses_isolated_profile_and_records_expiry(tmp_path):
    now = datetime(2026, 12, 8, 8, 0, tzinfo=timezone.utc)
    setup = Setup("NAS100", "M5", "long", "PDL", 1, 3, 1.05, 1.15, 1.1, 1.0, 1.3, .1, 8.5)
    record = {"setup": setup, "contract": {"tick_size": .01, "tick_value": 1.0,
              "volume_min": .01, "volume_step": .01}, "current_price": 1.1}
    service = FundService(data_provider=lambda: [record], state_dir=tmp_path,
        profile=AccountProfile.from_toml(Path(__file__).parents[1] / "config" / "accounts.toml", "headway_contest"),
        live_enabled=False, clock=lambda: now)

    with patch("phantom_fund.mcp_server.predict_setup_edge", return_value={"win_prob": .7, "expected_r": .4}):
        signals = service.scan_for_account("funded_5k", now)

    assert len(signals) == 1
    signal = signals[0]
    assert signal["account_id"] == "funded_5k"
    assert signal["symbol"] == "NAS100"
    assert signal["execution_enabled"] is False
    assert datetime.fromisoformat(signal["expires_at"]) == now + timedelta(minutes=15)


def test_headway_contest_scan_rejects_non_forex_symbols(tmp_path):
    from unittest.mock import patch
    now = datetime(2026, 12, 8, 8, 0, tzinfo=timezone.utc)
    setup = Setup("US30", "M5", "long", "PDL", 1, 3, 99.5, 100.5, 100, 99, 102, 1, 9)
    profile = AccountProfile.from_toml(Path(__file__).parents[1] / "config" / "accounts.toml", "headway_contest")
    svc = FundService(data_provider=lambda: [{"setup": setup, "contract": {"tick_size": .01, "tick_value": .1,
        "volume_min": .01, "volume_step": .01}}], state_dir=tmp_path, profile=profile, live_enabled=False, clock=lambda: now)
    with patch("phantom_fund.mcp_server.predict_setup_edge", return_value={"win_prob": .7, "expected_r": .4}):
        assert svc.scan_active_windows(now) == []


def test_live_mt5_bridge_requires_the_verified_contest_account():
    from types import SimpleNamespace
    from phantom_fund.bridge.mt5_bridge import MT5Bridge
    bridge = MT5Bridge(enabled=True, expected_login=201145482, expected_server="Headway-Real",
                       expected_account_type="contest", allowed_symbols=("EURUSD", "GBPUSD"))
    mt5 = SimpleNamespace(ACCOUNT_TRADE_MODE_CONTEST=1,
        account_info=lambda: SimpleNamespace(login=201145482, server="Headway-Real", trade_mode=1))
    assert bridge._account_matches(mt5)
    mt5.account_info = lambda: SimpleNamespace(login=201145482, server="Headway-Real", trade_mode=2)
    assert not bridge._account_matches(mt5)
    mt5.account_info = lambda: SimpleNamespace(login=123, server="Headway-Real", trade_mode=1)
    assert not bridge._account_matches(mt5)


def test_seven_gate_gauntlet_writes_shortlist_and_graveyard(tmp_path):
    good = evaluate_strategy([.5]*50, cost_per_trade=.05, neighbors=[[.4]*50, [.6]*50], baseline=[.1]*50, min_sample=30, simulations=200)
    bad = evaluate_strategy([-.3]*50, min_sample=30, simulations=200)
    assert good["survived"] and not bad["survived"]
    assert len(good["metrics"]["walk_forward_folds"]) == 3
    result = run_7gates({"good": {"trades": [.5]*50, "neighbors": [[.4]*50, [.6]*50], "baseline": [.1]*50, "min_sample": 30}, "bad": {"trades": [-.3]*50, "neighbors": [[-.2]*50], "baseline": [.1]*50, "min_sample": 30}}, tmp_path, simulations=100)
    assert result["good"]["survived"]
    assert "good" in (tmp_path/"shortlist.md").read_text()
    assert "bad" in (tmp_path/"graveyard.md").read_text()


def test_portfolio_status_includes_live_account_symbols_and_shield_limits(tmp_path):
    from types import SimpleNamespace
    profile = AccountProfile.from_toml(Path(__file__).parents[1] / "config" / "accounts.toml", "headway_contest")
    class Provider:
        def portfolio_status(self):
            return {"account_login": 201145482, "balance": 60.31, "equity": 61.12,
                    "open_positions": 1, "mt5_positions": [{"symbol": "EURUSD", "profit": 0.81}],
                    "daily_pnl": 0.81, "peak_equity": 61.12}
    service = FundService(data_provider=Provider(), state_dir=tmp_path, profile=profile,
                          live_enabled=True, mt5_bridge=SimpleNamespace())

    status = service.get_portfolio_status()

    assert status["account_login"] == 201145482
    assert status["balance"] == pytest.approx(60.31)
    assert status["equity"] == pytest.approx(61.12)
    assert status["open_positions"] == 1
    assert status["mt5_positions"] == [{"symbol": "EURUSD", "profit": 0.81}]
    assert status["daily_pnl"] == pytest.approx(0.81)
    assert status["allowed_symbols"] == ["EURUSD", "GBPUSD"]
    assert status["live_trading_enabled"] is True
    assert status["shield_limits"] == {"max_risk_per_trade": 5.0, "daily_loss_limit": 30.0,
                                       "max_drawdown_loss": 45.0, "max_positions": 1,
                                       "max_trades_per_window": 1}


def test_exporter_offline_fallback(tmp_path):

    exporter = MT5Exporter(mock_data={"EURUSD:M5": [{"time": 1, "open": 1.0}],
        "EURUSD:contract": {"tick_size": .0001, "tick_value": 1, "contract_size": 100000,
                            "volume_min": .01, "volume_step": .01, "spread": .0002}})
    assert exporter.export("EURUSD", tmp_path)["M5"].exists()
    assert exporter.contract("EURUSD")["volume_step"] == .01


def test_mcp_shadow_execution_rechecks_and_deduplicates(tmp_path):
    now = datetime(2026, 12, 7, 8, 0, tzinfo=timezone.utc)
    setup = Setup("EURUSD", "M5", "long", "PDL", 1, 3, 99.5, 100.5, 100.0, 99.0, 102.0, 1.0, 9.0)
    row = {"setup": setup, "contract": {"tick_size": .01, "tick_value": 1, "volume_min": .01, "volume_step": .01}}
    svc = FundService(data_provider=lambda: [row], state_dir=tmp_path, live_enabled=False, clock=lambda: now)
    with patch("phantom_fund.mcp_server.predict_setup_edge", return_value={"win_prob": .7, "expected_r": .4}):
        signals = svc.scan_active_windows(now)
    assert len(signals) == 1 and signals[0]["lot_size"] == pytest.approx(.12)
    trade = svc.execute_approved_signal(signals[0]["signal_id"], "context reviewed")
    assert trade["mode"] == "shadow" and trade["status"] == "shadow_filled"
    with pytest.raises(ValueError, match="duplicate_order_id"):
        svc.execute_approved_signal(signals[0]["signal_id"])
    assert "shadow" in (tmp_path/"trades.csv").read_text()


def test_execution_rejects_expired_approved_signal(tmp_path):
    now = [datetime(2026, 12, 7, 8, 0, tzinfo=timezone.utc)]
    setup = Setup("EURUSD", "M5", "long", "PDL", 1, 3, 99.5, 100.5, 100.0, 99.0, 102.0, 1.0, 9.0)
    row = {"setup": setup, "contract": {"tick_size": .01, "tick_value": 1,
           "volume_min": .01, "volume_step": .01}}
    service = FundService(data_provider=lambda: [row], state_dir=tmp_path, live_enabled=False,
                          clock=lambda: now[0])
    with patch("phantom_fund.mcp_server.predict_setup_edge", return_value={"win_prob": .7, "expected_r": .4}):
        signals = service.scan_active_windows(now[0])

    now[0] += timedelta(minutes=16)
    with pytest.raises(PermissionError, match="signal_expired"):
        service.execute_approved_signal(signals[0]["signal_id"])


def test_full_shadow_dry_run_writes_both_session_audits(tmp_path):
    from phantom_fund.cli import shadow_dry_run
    result = shadow_dry_run(tmp_path)
    assert result["ready"] and result["live_trading_enabled"] is False
    assert [cycle["window"] for cycle in result["cycles"]] == ["london", "nyse"]
    assert all(cycle["shadow_fill"] and cycle["symbols_processed"] == 6 for cycle in result["cycles"])
    assert len((tmp_path/"trades.csv").read_text(encoding="utf-8").splitlines()) == 3
    assert "London" in (tmp_path/"learning.md").read_text(encoding="utf-8")


def test_signal_hub_never_issues_executable_directives_in_shadow(monkeypatch):
    from fastapi.testclient import TestClient
    from phantom_fund.hub_api import app, service as hub_service
    monkeypatch.setenv("HUB_TOKEN_headway_demo", "receiver-token")
    monkeypatch.setattr(hub_service, "live_enabled", False)
    hub_service.signals["shadow-only"] = {"signal_id": "shadow-only", "symbol": "EURUSD", "side": "long",
        "entry": 1.1, "stop_loss": 1.0, "take_profit": 1.3, "score": 9.0, "created_at": "now",
        "status": "approved", "contract": {"tick_size": .01, "tick_value": 1, "volume_min": .01, "volume_step": .01}}
    response = TestClient(app).get("/v1/directives", headers={"Authorization": "Bearer receiver-token"})
    assert response.status_code == 200, response.text
    assert response.json() == {"mode": "shadow", "directives": []}
    hub_service.signals.pop("shadow-only", None)


def test_funded_hub_returns_expiring_local_sizing_directive_without_lot_size(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from fastapi.testclient import TestClient
    from phantom_fund.hub_api import app, service as hub_service

    now = datetime.now(timezone.utc)
    signal = {"signal_id": "funded-directive", "account_id": "funded_5k", "symbol": "NAS100",
        "broker_symbol": "NAS100", "side": "long", "entry": 100.0, "stop_loss": 99.0,
        "take_profit": 102.0, "score": 8.0, "created_at": now.isoformat(),
        "expires_at": (now + timedelta(minutes=15)).isoformat(), "status": "approved",
        "window": "london", "execution_enabled": False, "risk_fraction": .0025, "max_risk_per_trade": 12.5,
        "daily_loss_limit": 50.0, "max_drawdown_loss": 250.0, "max_positions": 1,
        "max_trades_per_window": 1}
    monkeypatch.setenv("HUB_TOKEN_funded_5k", "funded-token")
    hub_service.account_signals.setdefault("funded_5k", {})[signal["signal_id"]] = signal

    response = TestClient(app).get("/v1/directives", headers={"Authorization": "Bearer funded-token"})

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["mode"] == "hub"
    assert len(payload["directives"]) == 1
    directive = payload["directives"][0]
    assert directive["signal_id"] == "funded-directive"
    assert directive["execution_enabled"] is False
    assert directive["expires_at"] == signal["expires_at"]
    assert directive["risk_fraction"] == pytest.approx(.0025)
    assert directive["max_risk_per_trade"] == pytest.approx(12.5)
    assert directive["window"] == "london"
    assert directive["currency"] == "USD"
    assert "lot_size" not in directive


@pytest.fixture
def isolated_hub(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from fastapi.testclient import TestClient
    from phantom_fund import hub_api
    now = datetime.now(timezone.utc)
    profile = AccountProfile.from_toml(Path(__file__).parents[1] / "config" / "accounts.toml", "headway_contest")
    signal = dict(signal_id="hub-safe", account_id=profile.account_id, symbol="EURUSD", side="long",
                  entry=1.1, stop_loss=1.0, take_profit=1.3, score=9.0, window="london",
                  created_at=now.isoformat(), expires_at=(now + timedelta(minutes=10)).isoformat(),
                  status="approved", execution_enabled=True)
    fake = FundService(profile=profile, live_enabled=True, state_dir=tmp_path, data_provider=lambda: [])
    fake.signals = {"hub-safe": signal}
    monkeypatch.setattr(hub_api, "service", fake)
    monkeypatch.setenv("HUB_TOKEN_headway_contest", "isolated-token")
    return TestClient(hub_api.app), signal, {"Authorization": "Bearer isolated-token"}, fake


@pytest.mark.parametrize("field,value", [("score", float("nan")), ("score", float("inf")),
    ("score", "bad"), ("entry", 0), ("side", "wrong"), ("stop_loss", 1.2),
    ("expires_at", "2026-12-08T14:00:00"), ("created_at", "bad"),
    ("broker_symbol", "US30"), ("account_id", "funded_5k"),
    ("receiver_status", "filled"), ("receiver_status", "rejected")])
def test_hub_omits_unsafe_or_consumed_directives(isolated_hub, field, value):
    client, signal, headers, _ = isolated_hub
    signal[field] = value
    response = client.get("/v1/directives", headers=headers)
    assert response.status_code == 200
    assert response.json()["directives"] == []


def test_hub_requires_exact_boolean_execution_enablement(isolated_hub):
    client, signal, headers, _ = isolated_hub
    signal["execution_enabled"] = "false"
    response = client.get("/v1/directives", headers=headers)
    assert response.status_code == 200
    assert not response.json()["directives"][0]["execution_enabled"]


def test_hub_ack_cannot_adopt_an_unscoped_signal(isolated_hub):
    client, signal, headers, _ = isolated_hub
    signal.pop("account_id")
    response = client.post("/v1/ack", headers=headers,
                           json={"signal_id": signal["signal_id"], "status": "filled"})
    assert response.status_code == 404
    assert "receiver_status" not in signal


@pytest.mark.parametrize("previous,next_status", [("filled", "received"), ("filled", "rejected"), ("rejected", "received")])
def test_hub_ack_terminal_states_cannot_be_reopened(isolated_hub, previous, next_status):
    client, signal, headers, _ = isolated_hub
    signal["receiver_status"] = previous
    response = client.post("/v1/ack", headers=headers,
                           json={"signal_id": signal["signal_id"], "status": next_status})
    assert response.status_code == 409
    assert signal["receiver_status"] == previous


@pytest.mark.parametrize("ambiguous", [False, True])
def test_hub_requires_unambiguous_bearer_identity(isolated_hub, monkeypatch, ambiguous):
    client, _, headers, _ = isolated_hub
    if ambiguous:
        monkeypatch.setenv("HUB_TOKEN_funded_5k", "isolated-token")
    else:
        headers["Authorization"] = "isolated-token"
    response = client.get("/v1/directives", headers=headers)
    assert response.status_code in (401, 403)


def test_hub_primary_execution_does_not_consume_other_account_directive(isolated_hub):
    client, signal, headers, shared = isolated_hub
    from dataclasses import replace
    shared.profile = replace(shared.profile, account_id="another-primary")
    shared.account_signals = {"headway_contest": {signal["signal_id"]: signal}}
    shared.executed.add(signal["signal_id"])
    response = client.get("/v1/directives", headers=headers)
    assert response.status_code == 200
    assert len(response.json()["directives"]) == 1


def test_combined_hub_mount_broadcasts_mcp_scan_in_the_same_process(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    from phantom_fund import hub_api, mcp_server
    setup = Setup("NAS100", "M5", "long", "PDL", 1, 3, 99.5, 100.5, 100, 99, 102, 1, 9)
    row = {"setup": setup, "contract": {"tick_size": .01, "tick_value": 1,
           "volume_min": .01, "volume_step": .01}}
    shared = FundService(data_provider=lambda: [row], state_dir=tmp_path, live_enabled=False)
    monkeypatch.setattr(hub_api, "service", shared)
    monkeypatch.setattr(mcp_server, "service", shared)
    monkeypatch.setattr(mcp_server, "active_window", lambda _: "london")
    monkeypatch.setattr(mcp_server, "predict_setup_edge", lambda _: {"win_prob": .7, "expected_r": .4})
    monkeypatch.setenv("HUB_MCP_TOKEN", "mcp-admin-test-token")
    monkeypatch.setenv("HUB_TOKEN_funded_5k", "receiver-only-test-token")
    rpc = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
           "params": {"name": "scan_account_windows", "arguments": {"account_id": "funded_5k"}}}
    accept = {"Accept": "application/json, text/event-stream"}
    with TestClient(hub_api.app) as client:
        denied = client.post("/mcp/", headers={**accept, "Authorization": "Bearer receiver-only-test-token"}, json=rpc)
        assert denied.status_code == 403
        response = client.post("/mcp/", headers={**accept, "Authorization": "Bearer mcp-admin-test-token"}, json=rpc)
        assert response.status_code == 200, response.text
        assert response.json()["result"].get("isError") is not True, response.text
        poll = client.get("/v1/directives", headers={"Authorization": "Bearer receiver-only-test-token"})
        assert poll.status_code == 200, poll.text
        assert len(poll.json()["directives"]) == 1
        assert poll.json()["directives"][0]["signal_id"] == setup.signal_id
        assert poll.json()["directives"][0]["execution_enabled"] is False


def test_hub_primary_has_mcp_execution_owner(isolated_hub):
    client, signal, headers, _ = isolated_hub
    directive = client.get('/v1/directives', headers=headers).json()['directives'][0]
    assert directive['execution_enabled'] is False
    assert directive['execution_owner'] == 'mcp'
    assert client.post('/v1/claim', headers=headers, json={'signal_id': signal['signal_id']}).status_code == 409


@pytest.mark.parametrize('status', ['filled', 'rejected'])
def test_hub_ack_survives_cache_replacement_and_restart(isolated_hub, monkeypatch, status):
    from phantom_fund import hub_api
    client, signal, headers, shared = isolated_hub
    assert client.post('/v1/ack', headers=headers, json={'signal_id': signal['signal_id'], 'status': status}).status_code == 202
    # The scan clears/reconstructs the same identity without receiver_status.
    shared.signals.clear()
    shared.signals[signal['signal_id']] = {k: v for k, v in signal.items() if not k.startswith('receiver_')}
    assert client.get('/v1/directives', headers=headers).json()['directives'] == []
    restarted = FundService(profile=shared.profile, state_dir=shared.state_dir, live_enabled=True, data_provider=lambda: [])
    restarted.signals = shared.signals
    monkeypatch.setattr(hub_api, 'service', restarted)
    assert client.get('/v1/directives', headers=headers).json()['directives'] == []
    assert restarted.directive_receipt(shared.profile.account_id, signal['signal_id'])['status'] == status


def test_claim_is_atomic_across_services_and_account_scoped(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    services = [FundService(state_dir=tmp_path, live_enabled=False, data_provider=lambda: []) for _ in range(2)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda i: services[i % 2].claim_directive('secondary', 'same', 'receiver'), range(16)))
    assert sum(results) == 1
    assert services[0].claim_directive('other-account', 'same', 'receiver')
    restarted = FundService(state_dir=tmp_path, live_enabled=False, data_provider=lambda: [])
    assert not restarted.claim_directive('secondary', 'same', 'receiver')
    assert restarted.directive_receipt('secondary', 'same')['status'] == 'reserved'


def test_secondary_claim_api_allows_one_receiver_and_persists_receipt(isolated_hub, monkeypatch):
    from dataclasses import replace
    from concurrent.futures import ThreadPoolExecutor
    from phantom_fund import hub_api
    client, signal, headers, shared = isolated_hub
    receiver_profile = shared.profile
    shared.profile = replace(shared.profile, account_id='mcp-primary')
    shared.account_signals = {receiver_profile.account_id: {signal['signal_id']: signal}}
    monkeypatch.setattr(hub_api, '_profile', lambda _: receiver_profile)
    with ThreadPoolExecutor(max_workers=4) as pool:
        statuses = list(pool.map(lambda _: client.post('/v1/claim', headers=headers,
            json={'signal_id': signal['signal_id']}).status_code, range(8)))
    assert statuses.count(200) == 1
    assert statuses.count(409) == 7
    assert client.get('/v1/directives', headers=headers).json()['directives'] == []
    shared.account_signals.clear()  # delayed receipt after cache eviction / process restart
    response = client.post('/v1/ack', headers=headers,
        json={'signal_id': signal['signal_id'], 'status': 'submitted', 'detail': 'ticket-123'})
    assert response.status_code == 202
    assert shared.directive_receipt(receiver_profile.account_id, signal['signal_id'])['status'] == 'submitted'
    assert client.post('/v1/ack', headers=headers,
        json={'signal_id': signal['signal_id'], 'status': 'filled'}).status_code == 202
    assert client.post('/v1/ack', headers=headers,
        json={'signal_id': signal['signal_id'], 'status': 'received'}).status_code == 409


def test_receiver_claims_before_send_and_reports_receipts():
    source = (Path(__file__).parents[1] / 'mql5/ASTRO_Signal_Receiver.mq5').read_text()
    assert '"/v1/claim"' in source and '"/v1/ack"' in source
    assert source.index('if(!ClaimDirective(id))') < source.index('if(OrderSend(req,res)')
    assert 'AckDirective(id,"submitted"' in source
    assert 'AckDirective(id,"rejected"' in source


def test_receiver_fail_closed_account_and_local_loss_contract():
    source = (Path(__file__).parents[1] / "mql5" / "ASTRO_Signal_Receiver.mq5").read_text(encoding="utf-8")
    assert "ExpectedAccountId" in source and "ExpectedAccountLogin" in source and "ExpectedServer" in source
    assert "LocalRiskBudget" in source and "HistorySelect" in source
    assert "DEAL_COMMISSION" in source and "DEAL_FEE" in source
    assert 'JsonNumber(obj,"daily_loss_limit")' in source
    assert 'JsonNumber(obj,"max_drawdown_loss")' in source
    assert 'JsonNumber(obj,"baseline_equity")' in source
    assert "ACCOUNT_SERVER" in source and "GlobalVariablesFlush" in source
    assert "GlobalVariableSetOnCondition" in source
    assert "OrderCheck(req,check)" in source
    assert "max_positions<=0" in source and "max_trades<=0" in source
    assert "one_lot_pnl>=0" in source


def test_hub_reports_global_disabled_as_shadow(isolated_hub):
    client, _, headers, shared = isolated_hub
    shared.live_enabled = False
    payload = client.get("/v1/directives", headers=headers).json()
    assert payload["mode"] == "shadow"
    assert all(directive["execution_enabled"] is False for directive in payload["directives"])


def test_receiver_rejects_malformed_json_and_utc_expiry_and_uses_server_expiration():
    source = (Path(__file__).parents[1] / "mql5" / "ASTRO_Signal_Receiver.mq5").read_text(encoding="utf-8")
    assert "JsonValue" in source and "ValidNumberToken" in source
    assert 'StringFind(token,"e")' in source or "StringGetCharacter(token,p)==101" in source
    assert "created>utc" in source and "expiry-created>900" in source
    assert "InSession(window,utc)" in source
    assert 'suffix!="Z" && suffix!="+00:00"' in source
    assert "req.expiration=expiry+(TimeTradeServer()-TimeGMT())" in source
    assert 'StringFind(json,"\\\"signal_id\\\":\\\"",cursor)' not in source


def test_mt5_receiver_requires_expiry_local_equity_and_spread_sizing():
    source = (Path(__file__).parents[1] / "mql5" / "ASTRO_Signal_Receiver.mq5").read_text(encoding="utf-8")

    assert "ACCOUNT_EQUITY" in source
    assert "ACCOUNT_CURRENCY" in source
    assert "OrderCalcProfit" in source
    assert "SymbolInfoTick" in source
    assert "tick.ask" in source and "tick.bid" in source
    assert "ORDER_TIME_SPECIFIED" in source
    assert "expires_at" in source
    assert "execution_enabled" in source
    assert 'JsonNumber(obj,"lot_size")' not in source
