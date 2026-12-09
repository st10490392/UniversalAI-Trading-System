from datetime import datetime, timedelta, timezone

import pytest

from phantom_fund.quant import replay
from phantom_fund.quant.exporter import MT5Exporter
from phantom_fund.strategy.lsdf_engine import Candle, Setup


def fixture_bars():
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    bars = [Candle(start + timedelta(minutes=5*i), 100, 101, 99, 100) for i in range(18)]
    bars += [Candle(start + timedelta(minutes=90), 100, 101, 98, 100),
             Candle(start + timedelta(minutes=95), 100, 106, 100, 105.5),
             Candle(start + timedelta(minutes=100), 104, 106, 103, 105),
             Candle(start + timedelta(minutes=105), 103, 120, 90, 100)]
    return bars


def test_replays_actual_lsdf_pattern_stops_first_and_has_pre_outcome_features():
    result = replay.replay_bars('EURUSD', {'M5': fixture_bars()}, spread_price=.1, min_score=0)
    assert len(result) == 1
    row = result[0]
    assert row['realized_r'] == -1
    assert row['win'] is False
    assert row['setup_at'] < row['outcome_at']
    assert row['label_kind'] == 'historical_simulation_not_live'
    assert row['cost_r'] > 0
    assert set(row['features']) == {'score', 'atr', 'fvg_width', 'displacement', 'side_long'}
    assert row['outcome_reason'] == 'stop_first'
    assert result == replay.replay_bars('EURUSD', {'M5': fixture_bars()}, spread_price=.1, min_score=0)


def test_replay_never_uses_future_htf_or_peer_data(monkeypatch):
    original = replay.detect_setups
    snapshots = []
    def detect(symbol, bars, pools, **kwargs):
        available_at = bars[-1].time + timedelta(minutes=5)
        for tf, source in kwargs['htf'].items():
            assert all(b.time + timedelta(seconds=replay.DURATIONS[tf]) <= available_at for b in source)
        for source in kwargs['related'].values():
            assert all(b.time + timedelta(minutes=5) <= available_at for b in source)
        snapshots.append(kwargs)
        return original(symbol, bars, pools, **kwargs)
    monkeypatch.setattr(replay, 'detect_setups', detect)
    bars = fixture_bars()
    future = Candle(bars[-1].time + timedelta(days=1), 100, 110, 90, 109)
    frames = {'M5': bars, 'H4': [future]}
    rows = replay.replay_bars('EURUSD', frames, spread_price=.1, min_score=0,
        related_frames={'GBPUSD': {'M5': bars + [future]}})
    assert len(rows) == 1
    assert snapshots


def test_unresolved_trades_and_forming_bars_have_no_outcome():
    bars = fixture_bars()
    assert replay.replay_bars('EURUSD', {'M5': bars}, spread_price=.1, min_score=0,
        as_of=bars[-1].time + timedelta(minutes=4)) == []
    assert replay.replay_bars('EURUSD', {'M5': bars[:-1]}, spread_price=.1, min_score=0) == []


def test_rejects_unknown_costs_and_nonchronological_bars():
    with pytest.raises(ValueError):
        replay.replay_bars('EURUSD', {'M5': fixture_bars()}, spread_price=0)
    with pytest.raises(ValueError):
        replay.replay_bars('EURUSD', {'M5': list(reversed(fixture_bars()))}, spread_price=.1)


def test_export_csv_replay_records_snapshot_cost_proxy(tmp_path):
    import csv
    paths = {}
    for symbol, bars in [('EURUSD', fixture_bars())]:
        path = tmp_path / f'{symbol}_M5.csv'
        with path.open('w', newline='') as stream:
            writer = csv.DictWriter(stream, fieldnames=['time', 'open', 'high', 'low', 'close'])
            writer.writeheader()
            for b in bars:
                writer.writerow({'time': b.time.isoformat(), 'open': b.open, 'high': b.high, 'low': b.low, 'close': b.close})
        contract = tmp_path / f'{symbol}_contract.csv'
        contract.write_text('spread,tick_size\n.1,.01\n')
        paths[symbol] = {'M5': path, 'contract': contract}
    rows, audit = replay.replay_exports(paths, min_score=0)
    assert len(rows) == 1
    assert audit['spread_source'] == 'export_contract_snapshot_proxy_not_historical'
    assert audit['baseline_available'] is False
    assert audit['neighbor_available'] is False
    assert rows[0]['label_kind'] == 'historical_simulation_not_live'


def test_gap_stop_uses_worse_open_and_fill_bar_target_is_not_credited():
    bars = fixture_bars()
    bars[-1] = Candle(bars[-1].time, 90, 120, 89, 100)
    row = replay.replay_bars('EURUSD', {'M5': bars}, spread_price=.1, min_score=0)[0]
    assert row['realized_r'] < -1
    bars = fixture_bars()
    bars[-1] = Candle(bars[-1].time, 103, 120, 101.5, 110)
    assert replay.replay_bars('EURUSD', {'M5': bars}, spread_price=.1, min_score=0) == []


def test_short_replay_is_symmetric():
    bars = [Candle(b.time, 200-b.open, 200-b.low, 200-b.high, 200-b.close) for b in fixture_bars()]
    row = replay.replay_bars('EURUSD', {'M5': bars}, spread_price=.1, min_score=0)[0]
    assert row['realized_r'] == -1
    assert row['side_long'] == 0


def test_prefix_features_do_not_change_with_future_outcome():
    bars = fixture_bars()
    first = replay.replay_bars('EURUSD', {'M5': bars}, spread_price=.1, min_score=0)[0]
    bars[-1] = Candle(bars[-1].time, 103, 120, 89, 100)
    second = replay.replay_bars('EURUSD', {'M5': bars}, spread_price=.1, min_score=0)[0]
    assert first['features'] == second['features']
    assert first['setup_id'] == second['setup_id']


def test_export_rejects_invalid_peer_without_contaminating_valid_replay(tmp_path):
    import csv
    path = tmp_path / 'valid.csv'
    with path.open('w', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=['time', 'open', 'high', 'low', 'close'])
        writer.writeheader()
        for b in fixture_bars():
            writer.writerow({'time': b.time.isoformat(), 'open': b.open, 'high': b.high, 'low': b.low, 'close': b.close})
    spec = tmp_path / 'contract.csv'
    spec.write_text('spread\n.1\n')
    bad = tmp_path / 'bad.csv'
    bad.write_text('time,open,high,low,close\n2026-01-01T00:00:00,100,101,99,100\n')
    rows, audit = replay.replay_exports({'EURUSD': {'M5': path, 'contract': spec},
        'GBPUSD': {'M5': bad, 'contract': spec}}, min_score=0)
    assert len(rows) == 1
    assert audit['symbols_loaded'] == ['EURUSD']
    assert audit['errors']


def test_replay_rejects_numeric_timestamp_strings(tmp_path):
    spec = tmp_path / 'contract.csv'
    spec.write_text('spread\n.1\n')
    bars = tmp_path / 'bars.csv'
    bars.write_text('time,open,high,low,close\n1735689600,100,101,99,100\n')

    rows, audit = replay.replay_exports({'EURUSD': {'M5': bars, 'contract': spec}}, min_score=0)

    assert rows == []
    assert audit['symbols_loaded'] == []
    assert audit['errors']


def test_exporter_writes_bar_times_as_aware_iso8601(tmp_path):
    exporter = MT5Exporter(mock_data={"EURUSD:M5": [{"time": 1_733_644_800, "open": 1,
        "high": 2, "low": .5, "close": 1.5}]})

    path = exporter.export("EURUSD", tmp_path)["M5"]

    assert "1970-01-21T" not in path.read_text(encoding="utf-8")
    assert "2024-12-08T08:00:00+00:00" in path.read_text(encoding="utf-8")


def test_candle_model_rejects_naive_timestamp():
    with pytest.raises(ValueError, match="timezone-aware"):
        Candle(datetime(2026, 12, 8, 8), 1, 2, .5, 1.5)


def test_stale_peer_bars_do_not_supply_smt_evidence(monkeypatch):
    original = replay.detect_setups
    observed = []
    def detect(symbol, bars, pools, **kwargs):
        observed.append(kwargs['related'])
        return original(symbol, bars, pools, **kwargs)
    monkeypatch.setattr(replay, 'detect_setups', detect)
    stale = [Candle(b.time-timedelta(days=7), b.open, b.high, b.low, b.close) for b in fixture_bars()]
    replay.replay_bars('EURUSD', {'M5': fixture_bars()}, spread_price=.1, min_score=0,
        related_frames={'GBPUSD': {'M5': stale}})
    assert observed and all('GBPUSD' not in peers for peers in observed)
