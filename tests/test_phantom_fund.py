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
    result = run_7gates({"good": {"trades": [.5]*50, "neighbors": [[.4]*50, [.6]*50], "baseline": [.1]*50, "min_sample": 30}, "bad": {"trades": [-.3]*50, "neighbors": [[-.2]*50], "baseline": [.1]*50, "min_sample": 30}}, tmp_path, simulations=100)
    assert result["good"]["survived"]
    assert "good" in (tmp_path/"shortlist.md").read_text()
    assert "bad" in (tmp_path/"graveyard.md").read_text()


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
    assert response.status_code == 200
    assert response.json() == {"mode": "shadow", "directives": []}
    hub_service.signals.pop("shadow-only", None)
