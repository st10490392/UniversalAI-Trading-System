"""Offline tests with synthetic fixtures. They check safety behaviour, not profitability."""
import copy
import csv
import json
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

from hedge_fund import agent, broker, config, journal, lab, shield, strategies
from research_lab import add_indicators

NOW = datetime(2026, 12, 7, 14, 0, tzinfo=timezone.utc)


@pytest.fixture
def book():
    value = copy.deepcopy(config.load())
    value["news"]["covered_through"] = "2026-12-31"
    return value


def proposal(**changes):
    base = dict(id="p1", strategy="ny_breakout", symbol="XAUUSD", side="BUY", entry=4000.0, stop=3990.0,
                target=4030.0, bar_close=NOW - timedelta(seconds=30), reason="test")
    return shield.Proposal(**{**base, **changes})


def fresh():
    return shield.Account(balance=10000.0, peak=10000.0)


def check(book, account=None, p=None, now=NOW, **kw):
    return shield.check(book, account or fresh(), p or proposal(), now, **{"gates_passed": True, **kw})


def test_good_proposal_is_sized_from_the_stop(book):
    why, lots = check(book)
    assert why == [] and lots == 0.05          # 0.5% of 10,000 = 50; 10.00 stop x 100 = 1,000 per lot


@pytest.mark.parametrize("changes, expected", [
    ({"stop": 4010.0}, "wrong side"),
    ({"target": 4010.0}, "reward to risk"),
    ({"stop": float("nan")}, "invalid"),
    ({"symbol": "EURUSD"}, "mandate"),
    ({"stop": 3800.0, "target": 4600.0}, "minimum lot"),
    ({"bar_close": NOW - timedelta(minutes=20)}, "stale"),
    ({"bar_close": NOW + timedelta(hours=2)}, "stale or future"),
    ({"bar_close": datetime(2026, 12, 7, 14, 0)}, "timezone"),
])
def test_bad_proposals_are_blocked(book, changes, expected):
    why, lots = check(book, p=proposal(**changes))
    assert lots == 0 and any(expected in w for w in why)


def test_limits_news_and_gates_block(book):
    a = fresh()
    a.roll_day(NOW)
    a.consecutive_losses = 3
    assert "too many losses in a row today" in check(book, a)[0]
    assert check(book, a, proposal(bar_close=NOW + timedelta(days=1)), NOW + timedelta(days=1))[0] == []
    b = shield.Account(balance=8900.0, peak=10000.0)
    assert "kill switch is on" in check(book, b)[0] and b.killed
    c = shield.Account(balance=9710.0, peak=10000.0, day="2026-12-07", day_start=10000.0)
    assert "daily loss limit" in check(book, c)[0]
    assert "strategy has not passed all 7 gates" in check(book, gates_passed=False)[0]
    assert "STOP file present" in check(book, stop_file=True)[0]
    book["news"]["events_utc"] = ["2026-12-07T14:20:00+00:00"]
    assert any("blackout" in w for w in check(book)[0])
    book["news"]["covered_through"] = ""
    assert any("calendar" in w for w in check(book)[0])


def test_nothing_opens_without_approval_and_never_twice(book, tmp_path):
    account = fresh()
    assert broker.submit(book, tmp_path, account, proposal(), NOW, gates_passed=True)[0] == []
    assert account.open == [] and list(account.pending) == ["p1"]
    assert broker.approve(book, tmp_path, account, "p1", NOW, gates_passed=True) == []
    reloaded = broker.load_account(book, tmp_path)          # survives a restart
    assert len(reloaded.open) == 1
    assert broker.approve(book, tmp_path, reloaded, "p1", NOW, gates_passed=True)
    assert "duplicate proposal" in broker.submit(book, tmp_path, reloaded, proposal(), NOW, gates_passed=True)[0]


def test_late_approval_is_rejected(book, tmp_path):
    account = fresh()
    broker.submit(book, tmp_path, account, proposal(), NOW, gates_passed=True)
    why = broker.approve(book, tmp_path, account, "p1", NOW + timedelta(hours=1), gates_passed=True)
    assert any("stale" in w for w in why) and account.open == []


@pytest.mark.parametrize("bar, exit_price", [
    ({"open": 3995.0, "high": 4040.0, "low": 3989.0}, 3990.0),    # both touched: stop wins
    ({"open": 3970.0, "high": 3975.0, "low": 3960.0}, 3970.0),    # gapped through the stop
    ({"open": 4001.0, "high": 4031.0, "low": 4000.0}, 4030.0),
])
def test_paper_exits_partial_fill_and_journal(book, tmp_path, bar, exit_price):
    account = fresh()
    broker.submit(book, tmp_path, account, proposal(), NOW, gates_passed=True)
    broker.approve(book, tmp_path, account, "p1", NOW, gates_passed=True, fill_ratio=.6)
    assert account.open[0]["lots"] == 0.03
    broker.settle(book, tmp_path, account, {"time": NOW, "close": bar["open"], "spread": .1, **bar})
    row = next(csv.DictReader((tmp_path / "trades.csv").open()))
    assert float(row["exit_price"]) == exit_price and row["mode"] == "PAPER" and row["fees"] == ""
    assert account.open == [] and account.balance == pytest.approx(10000 + (exit_price - 4000) * 3)
    with pytest.raises(ValueError):
        journal.record_trade(tmp_path, {"made_up": 1})


def test_playbook_cannot_raise_risk_past_ceiling(tmp_path):
    text = config.PLAYBOOK.read_text().replace("risk_per_trade_pct = 0.5", "risk_per_trade_pct = 5.0")
    (tmp_path / "p.toml").write_text(text)
    with pytest.raises(ValueError):
        config.load(tmp_path / "p.toml")


def market(bars=900, seed=1):
    rng = np.random.default_rng(seed)
    close = 4000 + rng.normal(0, 3, bars).cumsum()
    opening = np.r_[4000, close[:-1]]
    frame = pd.DataFrame({
        "time": pd.date_range("2026-01-05", periods=bars, freq="15min", tz="UTC"), "open": opening,
        "high": np.maximum(opening, close) + 1, "low": np.minimum(opening, close) - 1, "close": close,
        "tick_volume": 100, "spread_points": 20.0, "point_size": .01, "tick_size": .01, "tick_value": 1.0})
    frame = add_indicators(frame)
    frame["ema200"] = frame.close.ewm(span=200, adjust=False, min_periods=200).mean()
    return frame


@pytest.mark.parametrize("name", strategies.STRATEGIES)
def test_signals_do_not_look_ahead(name):
    full = market()
    cut = market().iloc[:600].copy()
    cut.attrs = {}
    params = strategies.STRATEGIES[name]["grid"][0]
    a, stop_a = strategies.signals(name, full, params)
    b, stop_b = strategies.signals(name, cut, params)
    assert np.array_equal(a[:600], b) and np.allclose(stop_a[:600], stop_b, equal_nan=True)


def test_simulated_trades_enter_next_bar_once_a_day():
    data = market()
    sides = np.ones(len(data), dtype=int)
    trades = lab.Market(data).run(sides, data.close.to_numpy() - 20, 2.0, sides != 0)
    days = [t["time"][:10] for t in trades]
    assert trades and len(days) == len(set(days))
    assert all(data.time.iloc[t["exit_index"]].hour < 21 for t in trades)


def reply(name, **args):
    return {"tool_calls": [{"id": "1", "function": {"name": name, "arguments": json.dumps(args)}}]}


def desk(tmp_path, book):
    return agent.Desk(market(), book, fresh(), {}, tmp_path)


def test_agent_can_read_then_propose(book, tmp_path):
    script = iter([reply("get_candles", timeframe="H1", count=5), reply("get_market_state"),
                   reply("get_account"), reply("propose_trade", side="BUY", stop=1, target=2, reason="x")])
    assert agent.run(desk(tmp_path, book), lambda _: next(script))["action"] == "propose"


@pytest.mark.parametrize("call", [
    lambda _: reply("place_order", side="BUY"),
    lambda _: reply("get_account"),
    lambda _: {"content": "BUY NOW"},
    lambda _: (_ for _ in ()).throw(TimeoutError("slow API")),
])
def test_agent_fails_closed(book, tmp_path, call):
    assert agent.run(desk(tmp_path, book), call)["action"] == "stand_down"
