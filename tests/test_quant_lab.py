from __future__ import annotations

import csv
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from phantom_fund.quant.nightly_lab import run_nightly_lab


class FakeExporter:
    def __init__(self):
        self.connected = False
        self.exports: list[str] = []

    def connect(self):
        self.connected = True
        return True

    def export(self, symbol, output_dir, count=5000):
        self.exports.append(symbol)
        path = Path(output_dir) / f"{symbol}_M5.csv"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("time,open\n1,1.0\n", encoding="utf-8")
        return {"M5": path}

    def close(self):
        self.connected = False


def _write_labels(path: Path):
    fields = ["candidate", "role", "win", "realized_r", "cost_r", "score", "atr",
              "setup_id", "setup_at", "outcome_at", "parent_candidate"]
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for i in range(120):
            win = i % 5 != 0
            r = .8 if win else -.2
            for candidate, role, result in (
                ("smc_v1", "candidate", r), ("baseline", "baseline", .1),
                ("neighbor_1", "neighbor", r - .02),
            ):
                writer.writerow({"candidate": candidate, "role": role, "win": str(win).lower(),
                                 "realized_r": result, "cost_r": .02, "score": 8.5 + i / 100,
                                 "atr": 1.0 + i / 10, "setup_id": f"fixture-{i}",
                                 "setup_at": (datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(hours=i)).isoformat(),
                                 "outcome_at": (datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(hours=i, minutes=30)).isoformat(),
                                 "parent_candidate": "smc_v1"})


def test_nightly_lab_exports_runs_stressed_walk_forward_and_trains(tmp_path):
    exporter = FakeExporter()
    labels = tmp_path / "labeled_setups.csv"
    _write_labels(labels)

    result = run_nightly_lab(exporter=exporter, state_dir=tmp_path / "state", data_dir=tmp_path / "bars",
                             labeled_setups=labels, symbols=("EURUSD", "NAS100"), simulations=20)

    assert exporter.exports == ["EURUSD", "NAS100"]
    assert result["exports_ok"] == 2
    assert result["cost_multiplier"] == 2
    assert result["walk_forward_splits"] == 3
    assert result["model_status"] == "trained"
    assert (tmp_path / "state" / "setup_edge.pkl").exists()
    assert len(result["gates"]["smc_v1"]["metrics"]["walk_forward_folds"]) == 3
    assert "smc_v1" in (tmp_path / "state" / "shortlist.md").read_text(encoding="utf-8")


def test_nightly_lab_does_not_fabricate_labels_or_model(tmp_path):
    exporter = FakeExporter()

    result = run_nightly_lab(exporter=exporter, state_dir=tmp_path / "state", data_dir=tmp_path / "bars",
                             labeled_setups=tmp_path / "missing.csv", symbols=("EURUSD",), simulations=5)

    assert result["model_status"] == "skipped_no_labeled_setups"
    assert result["bar_to_label_pipeline"] == "available_conservative_closed_bar_replay"
    assert result["model_oos_validated"] is False
    assert result["evaluation_kind"] == "chronological_return_screen_no_strategy_refit"
    assert not (tmp_path / "state" / "setup_edge.pkl").exists()
    assert "No audited labeled setup records" in (tmp_path / "state" / "graveyard.md").read_text(encoding="utf-8")


def _scan_service(tmp_path, monkeypatch, record):
    import phantom_fund.mcp_server as fund
    from phantom_fund.shield import AccountProfile, AccountRegistry
    headway = AccountProfile(account_id="headway_contest", account_login=123, balance=60.31,
                             risk_fraction=.10, max_risk_per_trade=5, daily_loss_limit=30,
                             max_drawdown_loss=45, live_trading_enabled=True)
    funded = AccountProfile(account_id="funded_5k", balance=5000, max_risk_per_trade=12.5)
    monkeypatch.setattr(fund, "predict_setup_edge", lambda _: {"win_prob": .7, "expected_r": .4})
    service = fund.FundService(data_provider=lambda: [record], state_dir=tmp_path,
        profile=headway, account_registry=AccountRegistry({"headway_contest": headway, "funded_5k": funded}),
        calendar_path=tmp_path / "absent-calendar", live_enabled=False)
    return service


def _scan_record():
    from phantom_fund.strategy.lsdf_engine import Setup
    return {"setup": Setup("EURUSD", "M5", "long", "PDL", 1, 3, 99.5, 100.5, 100, 99, 102, 1, 9),
            "account_login": 123, "equity": 60.31, "peak_equity": 60.31, "daily_pnl": 0,
            "events": [], "contract": {"tick_size": .01, "tick_value": 1,
                                         "volume_min": .01, "volume_step": .01}}


def test_named_primary_scan_enforces_own_position_limit(tmp_path, monkeypatch):
    record = {**_scan_record(), "open_positions": 1}
    service = _scan_service(tmp_path, monkeypatch, record)
    assert service.scan_for_account("headway_contest", datetime(2026, 12, 8, 8, tzinfo=timezone.utc)) == []


def test_other_accounts_trade_count_does_not_block_funded_shadow(tmp_path, monkeypatch):
    record = {**_scan_record(), "trades_this_window": 1, "daily_pnl": -30, "open_positions": 1}
    service = _scan_service(tmp_path, monkeypatch, record)
    signals = service.scan_for_account("funded_5k", datetime(2026, 12, 8, 8, tzinfo=timezone.utc))
    assert len(signals) == 1
    assert signals[0]["lot_size"] == pytest.approx(.12)
    assert signals[0]["execution_enabled"] is False
    assert service.signals == {}


def test_multi_account_scan_uses_one_market_snapshot_and_separate_caches(tmp_path, monkeypatch):
    service = _scan_service(tmp_path, monkeypatch, _scan_record())
    calls = []
    def provider():
        calls.append(1)
        return [_scan_record()]
    service.data_provider = provider
    result = service.scan_all_accounts(datetime(2026, 12, 8, 8, tzinfo=timezone.utc))
    assert len(calls) == 1
    assert result["headway_contest"][0]["lot_size"] == pytest.approx(.05)
    assert result["funded_5k"][0]["lot_size"] == pytest.approx(.12)
    assert result["funded_5k"][0]["execution_enabled"] is False
    assert service.signals is not service.account_signals["funded_5k"]


def test_seven_gates_stresses_each_trade_cost_in_forward_folds():
    from phantom_fund.quant.backtest_7gates import evaluate_strategy
    result = evaluate_strategy([.5] * 120, costs=[0] * 60 + [.4] * 60,
        neighbors=[[.4] * 120], baseline=[.1] * 120, simulations=20)
    assert result["gates"]["walk_forward_oos"] is False
    assert result["gates"]["monte_carlo_luck"] is False or result["metrics"]["2x_cost_mean_r"] > 0
    assert all(fold["mean_r"] == pytest.approx(-.3) for fold in result["metrics"]["walk_forward_folds"])


@pytest.mark.parametrize("bad_field,bad_value", [
    ("cost_r", "-.01"), ("setup_at", ""), ("outcome_at", "2099-01-01T00:00:00+00:00"),
    ("outcome_at", "2025-01-01T00:00:00+00:00"), ("setup_id", ""),
])
def test_lab_rejects_unauditable_labels_without_replacing_model(tmp_path, bad_field, bad_value):
    labels = tmp_path / "labels.csv"
    _write_labels(labels)
    with labels.open(newline="", encoding="utf-8") as stream:
        rows = list(csv.DictReader(stream))
    rows[0][bad_field] = bad_value
    with labels.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0])
        writer.writeheader()
        writer.writerows(rows)
    state = tmp_path / "state"
    state.mkdir()
    model = state / "setup_edge.pkl"
    model.write_bytes(b"previous-good-model")
    report = run_nightly_lab(exporter=FakeExporter(), state_dir=state, data_dir=tmp_path / "bars",
                             labeled_setups=labels, symbols=(), simulations=5)
    assert report["model_status"] == "skipped_invalid_labeled_setups"
    assert report["gates"] == {}
    assert report["errors"]
    assert model.read_bytes() == b"previous-good-model"


def test_lab_sorts_chronologically_and_excludes_post_outcome_features(tmp_path, monkeypatch):
    from phantom_fund.quant.nightly_lab import SetupEdgeModel
    labels = tmp_path / "labels.csv"
    _write_labels(labels)
    with labels.open(newline="", encoding="utf-8") as stream:
        rows = list(csv.DictReader(stream))
    for row in rows:
        row["future_pnl"] = "999"
    with labels.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0])
        writer.writeheader()
        writer.writerows(reversed(rows))
    captured = []
    original = SetupEdgeModel.fit
    def fit(model, features):
        captured.extend(features)
        return original(model, features)
    monkeypatch.setattr(SetupEdgeModel, "fit", fit)
    report = run_nightly_lab(exporter=FakeExporter(), state_dir=tmp_path / "state", data_dir=tmp_path / "bars",
                             labeled_setups=labels, symbols=(), simulations=5)
    assert report["model_status"] == "trained"
    assert captured[0]["score"] == 8.5
    assert all(set(row) == {"score", "atr", "win", "realized_r"} for row in captured)


def test_lab_passes_per_row_costs_to_chronological_gate(tmp_path):
    labels = tmp_path / "labels.csv"
    _write_labels(labels)
    with labels.open(newline="", encoding="utf-8") as stream:
        rows = list(csv.DictReader(stream))
    candidates = [row for row in rows if row["role"] == "candidate"]
    for i, row in enumerate(candidates):
        row["realized_r"] = ".5"
        row["cost_r"] = "0" if i < 60 else ".4"
    with labels.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0])
        writer.writeheader()
        writer.writerows(rows)
    report = run_nightly_lab(exporter=FakeExporter(), state_dir=tmp_path / "state", data_dir=tmp_path / "bars",
                             labeled_setups=labels, symbols=(), simulations=5)
    assert report["gates"]["smc_v1"]["gates"]["walk_forward_oos"] is False


def test_lab_never_uses_unrelated_candidates_as_neighbors_or_baselines(tmp_path):
    labels = tmp_path / "labels.csv"
    _write_labels(labels)
    with labels.open(newline="", encoding="utf-8") as stream:
        rows = list(csv.DictReader(stream))
    for row in rows:
        if row["role"] != "candidate":
            row["parent_candidate"] = "unrelated_strategy"
    with labels.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0])
        writer.writeheader()
        writer.writerows(rows)
    report = run_nightly_lab(exporter=FakeExporter(), state_dir=tmp_path / "state", data_dir=tmp_path / "bars",
                             labeled_setups=labels, symbols=(), simulations=5)
    gates = report["gates"]["smc_v1"]["gates"]
    assert gates["neighbor_robustness"] is False
    assert gates["baseline"] is False


def test_monte_carlo_gate_uses_stressed_not_gross_returns():
    from phantom_fund.quant.backtest_7gates import evaluate_strategy
    result = evaluate_strategy([.1] * 120, cost_per_trade=.1, simulations=20)
    assert result["gates"]["monte_carlo_luck"] is False
    assert result["metrics"]["monte_carlo_positive_fraction"] == 0


def test_lab_does_not_promote_model_when_no_candidate_survives(tmp_path):
    labels = tmp_path / "labels.csv"
    _write_labels(labels)
    with labels.open(newline="", encoding="utf-8") as stream:
        rows = list(csv.DictReader(stream))
    for row in rows:
        if row["role"] == "candidate":
            row["realized_r"] = "-.2"
    with labels.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0])
        writer.writeheader()
        writer.writerows(rows)
    state = tmp_path / "state"
    state.mkdir()
    artifact = state / "setup_edge.pkl"
    artifact.write_bytes(b"previous-good-model")
    report = run_nightly_lab(exporter=FakeExporter(), state_dir=state, data_dir=tmp_path / "bars",
                             labeled_setups=labels, symbols=(), simulations=5)
    assert report["model_status"] == "skipped_no_surviving_candidates"
    assert artifact.read_bytes() == b"previous-good-model"


def test_gate_artifacts_are_strict_json_even_without_losses(tmp_path):
    import json
    from phantom_fund.quant.backtest_7gates import run_7gates
    result = run_7gates({"winner": {"trades": [.5] * 120, "neighbors": [[.4] * 120],
                                   "baseline": [.1] * 120}}, tmp_path, simulations=5)
    def reject_nonfinite(value):
        raise ValueError(value)
    decoded = json.loads((tmp_path / "7gates.json").read_text(), parse_constant=reject_nonfinite)
    assert decoded == result
    assert result["winner"]["metrics"]["profit_factor"] is None
    assert result["winner"]["survived"] is True


def test_lab_does_not_count_contract_only_exports_as_bars(tmp_path):
    class ContractOnlyExporter(FakeExporter):
        def export(self, symbol, output_dir, count=5000):
            path = Path(output_dir) / f"{symbol}_contract.csv"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("tick_size,tick_value\n.01,1\n", encoding="utf-8")
            return {"contract": path}
    exporter = ContractOnlyExporter()
    report = run_nightly_lab(exporter=exporter, state_dir=tmp_path / "state", data_dir=tmp_path / "bars",
        labeled_setups=tmp_path / "missing.csv", symbols=(symbol for symbol in ("EURUSD",)), simulations=5)
    assert report["exports_ok"] == 0
    assert report["symbols"] == ["EURUSD"]
    assert any("no bar data" in error for error in report["errors"])
    assert exporter.connected is False


def test_scan_preserves_explicit_primary_profile_over_registry_policy(tmp_path, monkeypatch):
    from dataclasses import replace
    import phantom_fund.mcp_server as fund
    from phantom_fund.shield import AccountRegistry
    original = _scan_service(tmp_path, monkeypatch, _scan_record())
    profile = replace(original.profile, max_risk_per_trade=2)
    service = fund.FundService(data_provider=lambda: [_scan_record()], state_dir=tmp_path,
        profile=profile, account_registry=original.accounts, calendar_path=tmp_path / "absent", live_enabled=False)
    signals = service.scan_active_windows(datetime(2026, 12, 8, 8, tzinfo=timezone.utc))
    assert signals[0]["lot_size"] == pytest.approx(.02)
    assert signals[0]["max_risk_per_trade"] == 2


def test_lab_neighbor_gate_uses_neighbors_own_doubled_costs(tmp_path):
    labels = tmp_path / "labels.csv"
    _write_labels(labels)
    with labels.open(newline="", encoding="utf-8") as stream:
        rows = list(csv.DictReader(stream))
    for row in rows:
        if row["role"] == "neighbor":
            row["cost_r"] = ".6"
    with labels.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0])
        writer.writeheader()
        writer.writerows(rows)
    report = run_nightly_lab(exporter=FakeExporter(), state_dir=tmp_path / "state", data_dir=tmp_path / "bars",
                             labeled_setups=labels, symbols=(), simulations=5)
    assert report["gates"]["smc_v1"]["gates"]["neighbor_robustness"] is False


@pytest.mark.parametrize("kwargs", [
    {"trades": [float("inf")] * 120}, {"trades": [float("nan")] * 120},
    {"cost_per_trade": -.1}, {"costs": [-.1] * 120}, {"simulations": 0},
    {"walk_forward_splits": 0}, {"min_sample": 0}, {"neighbors": [[float("inf")]]},
    {"baseline": [float("nan")]},
])
def test_seven_gates_rejects_invalid_numeric_inputs(kwargs):
    from phantom_fund.quant.backtest_7gates import evaluate_strategy
    arguments = {"trades": [.5] * 120, "neighbors": [[.4] * 120], "baseline": [.1] * 120,
                 "simulations": 5, **kwargs}
    with pytest.raises(ValueError):
        evaluate_strategy(**arguments)


def test_scan_removes_cached_approval_after_risk_state_changes(tmp_path, monkeypatch):
    record = _scan_record()
    service = _scan_service(tmp_path, monkeypatch, record)
    now = datetime(2026, 12, 8, 8, tzinfo=timezone.utc)
    assert service.scan_for_account("headway_contest", now)
    record["open_positions"] = 1
    assert service.scan_for_account("headway_contest", now) == []
    assert service.signals == {}


def test_label_reader_rejects_duplicate_setup_outcomes(tmp_path):
    from phantom_fund.quant.nightly_lab import _read_labeled_rows
    labels = tmp_path / "labels.csv"
    _write_labels(labels)
    with labels.open(newline="", encoding="utf-8") as stream:
        rows = list(csv.DictReader(stream))
    with labels.open("a", newline="", encoding="utf-8") as stream:
        csv.DictWriter(stream, fieldnames=rows[0]).writerow(rows[0])
    with pytest.raises(ValueError, match="duplicate"):
        _read_labeled_rows(labels)


def test_nightly_cli_does_not_bootstrap_live_mcp_service(tmp_path, monkeypatch, capsys):
    import builtins
    from phantom_fund.quant import nightly_lab
    from phantom_fund.shield import AccountProfile, AccountRegistry
    from phantom_fund.bridge.mt5_mcp_client import MT5MCPClient
    registry = AccountRegistry({"fixture": AccountProfile(account_id="fixture")})
    monkeypatch.setattr(AccountRegistry, "from_toml", classmethod(lambda cls, path: registry))
    monkeypatch.setattr(MT5MCPClient, "from_env", classmethod(lambda cls: None))
    class IsolatedExporter(FakeExporter):
        def export(self, symbol, output_dir, count=5000):
            assert Path(output_dir).is_relative_to(tmp_path), "export path escaped scratch state"
            return super().export(symbol, output_dir, count)
    monkeypatch.setattr(nightly_lab, "MT5Exporter", lambda **kwargs: IsolatedExporter())
    original_import = builtins.__import__
    def guarded_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name.endswith("mcp_server") or "mcp_server" in (fromlist or ()):
            raise AssertionError("nightly must not bootstrap live MCP service")
        return original_import(name, globals, locals, fromlist, level)
    monkeypatch.setattr(builtins, "__import__", guarded_import)
    monkeypatch.delenv("FUND_EXPORT_DIR", raising=False)
    monkeypatch.delenv("FUND_LABELED_SETUPS", raising=False)
    assert nightly_lab.main(["--state-dir", str(tmp_path / "state"),
        "--symbols", "EURUSD", "--simulations", "5"]) == 0
    import json
    report = json.loads(capsys.readouterr().out)
    assert report["bar_to_label_pipeline"] == "available_conservative_closed_bar_replay"
    assert Path(report["export_dir"]).is_relative_to(tmp_path / "state" / "exports")
    assert Path(report["label_source"]) == tmp_path / "state" / "labeled_setups.csv"


def test_fund_predictor_reloads_model_artifact_after_nightly_refresh(tmp_path, monkeypatch):
    import phantom_fund.mcp_server as fund

    class Model:
        def predict_setup_edge(self, features):
            return {"win_prob": .81, "expected_r": .35}

    artifact = tmp_path / "setup_edge.pkl"
    artifact.write_bytes(b"trained-model")
    monkeypatch.setattr(fund, "MODEL_PATH", artifact, raising=False)
    monkeypatch.setattr(fund, "_loaded_model", None, raising=False)
    monkeypatch.setattr(fund, "_loaded_model_mtime_ns", None, raising=False)
    monkeypatch.setattr(fund.SetupEdgeModel, "load", classmethod(lambda cls, path: Model()))

    assert fund.predict_setup_edge({"score": 9.0}) == {"win_prob": .81, "expected_r": .35}


def test_lab_replays_exported_bars_into_real_simulation_labels_without_approval(tmp_path):
    from phantom_fund.strategy.lsdf_engine import Candle
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    bars = [Candle(start + timedelta(minutes=5*i), 100, 101, 99, 100) for i in range(18)]
    bars += [Candle(start + timedelta(minutes=90), 100, 101, 98, 100),
             Candle(start + timedelta(minutes=95), 100, 106, 100, 105.5),
             Candle(start + timedelta(minutes=100), 104, 106, 103, 105),
             Candle(start + timedelta(minutes=105), 103, 120, 90, 100)]
    class ReplayExporter(FakeExporter):
        def export(self, symbol, output_dir, count=5000):
            root = Path(output_dir)
            root.mkdir(parents=True, exist_ok=True)
            frames = {'M5': bars if symbol == 'EURUSD' else [Candle(b.time, 100, 101, 99, 100) for b in bars]}
            for tf, hours in [('H4', 4), ('D1', 24)]:
                frames[tf] = [Candle(start - timedelta(hours=hours*(21-i)), 100+i, 102+i, 99+i, 101+i) for i in range(20)]
            paths = {}
            for tf, source in frames.items():
                path = root / f'{symbol}_{tf}.csv'
                with path.open('w', newline='') as stream:
                    writer = csv.DictWriter(stream, fieldnames=['time', 'open', 'high', 'low', 'close'])
                    writer.writeheader()
                    for b in source:
                        writer.writerow({'time': b.time.isoformat(), 'open': b.open, 'high': b.high, 'low': b.low, 'close': b.close})
                paths[tf] = path
            path = root / f'{symbol}_contract.csv'
            path.write_text('spread,tick_size\n.1,.01\n')
            paths['contract'] = path
            return paths
    report = run_nightly_lab(exporter=ReplayExporter(), state_dir=tmp_path / 'state',
        data_dir=tmp_path / 'exports', labeled_setups=tmp_path / 'missing.csv',
        symbols=('EURUSD', 'GBPUSD'), simulations=5)
    assert report['replayed_rows'] == 1
    assert report['labeled_rows'] == 1
    assert report['label_source'] == str(tmp_path / 'state' / 'replayed_setups.csv')
    labels = list(csv.DictReader((tmp_path / 'state' / 'replayed_setups.csv').open()))
    assert labels[0]['label_kind'] == 'historical_simulation_not_live'
    assert float(labels[0]['realized_r']) == -1
    assert report['gates']['lsdf_replay_v1_EURUSD']['survived'] is False
    assert report['gates']['lsdf_replay_v1_EURUSD']['gates']['baseline'] is False
    assert report['gates']['lsdf_replay_v1_EURUSD']['gates']['neighbor_robustness'] is False
    assert report['model_status'] == 'skipped_no_surviving_candidates'
    assert not (tmp_path / 'state' / 'setup_edge.pkl').exists()
