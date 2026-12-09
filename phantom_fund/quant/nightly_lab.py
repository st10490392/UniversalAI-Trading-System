"""Nightly read-only export, stressed 7-gate evaluation, and labeled-model refresh."""
from __future__ import annotations

import argparse
import csv
import json
import math
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .backtest_7gates import run_7gates
from .exporter import MT5Exporter, TIMEFRAMES
from .model import SetupEdgeModel
from .replay import replay_exports
from ..time_utils import parse_aware_iso8601

_MODEL_EXCLUDED = {"candidate", "role", "win", "realized_r", "cost_r", "setup_id", "outcome_at", "setup_at", "parent_candidate"}
_MODEL_FEATURES = {"score", "atr", "fvg_width", "displacement", "side_long"}


def _read_labeled_rows(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    with path.open(newline="", encoding="utf-8") as stream:
        reader = csv.DictReader(stream)
        required = {"candidate", "role", "win", "realized_r", "cost_r", "setup_id", "setup_at", "outcome_at"}
        if not required.issubset(reader.fieldnames or ()):
            raise ValueError(f"labeled setup CSV must include: {', '.join(sorted(required))}")
        rows = []
        seen = set()
        for line, raw in enumerate(reader, start=2):
            win_raw = str(raw.get("win", "")).strip().lower()
            if win_raw not in {"1", "0", "true", "false", "yes", "no", "win", "loss"}:
                raise ValueError(f"invalid win label at row {line}")
            row: dict[str, Any] = dict(raw)
            row["candidate"] = str(raw["candidate"]).strip()
            row["role"] = str(raw["role"]).strip().lower()
            row["win"] = win_raw in {"1", "true", "yes", "win"}
            if not row["candidate"] or row["role"] not in {"candidate", "baseline", "neighbor"}:
                raise ValueError(f"invalid candidate/role at row {line}")
            for key in ("realized_r", "cost_r"):
                try:
                    value = float(raw[key])
                except (TypeError, ValueError) as exc:
                    raise ValueError(f"invalid {key} at row {line}") from exc
                if not math.isfinite(value):
                    raise ValueError(f"non-finite {key} at row {line}")
                row[key] = value
            for key, value in raw.items():
                if key not in _MODEL_EXCLUDED and value not in (None, ""):
                    try:
                        numeric = float(value)
                    except (TypeError, ValueError):
                        continue
                    if math.isfinite(numeric):
                        row[key] = numeric
            if row["cost_r"] < 0:
                raise ValueError(f"negative cost_r at row {line}")
            if not str(raw.get("setup_id", "")).strip():
                raise ValueError(f"missing setup_id at row {line}")
            identity = (row["candidate"], row["role"], str(row.get("parent_candidate", "")), row["setup_id"])
            if identity in seen:
                raise ValueError(f"duplicate setup outcome at row {line}")
            seen.add(identity)
            for key in ("setup_at", "outcome_at"):
                try:
                    stamp = parse_aware_iso8601(raw[key])
                except (ValueError, TypeError, AttributeError) as exc:
                    raise ValueError(f"invalid {key} at row {line}") from exc
                if stamp.tzinfo is None or stamp.utcoffset() is None:
                    raise ValueError(f"timezone required for {key} at row {line}")
                row[key] = stamp.astimezone(timezone.utc)
            if not row["setup_at"] < row["outcome_at"] <= datetime.now(timezone.utc):
                raise ValueError(f"invalid outcome chronology at row {line}")
            rows.append(row)
        return sorted(rows, key=lambda row: (row["setup_at"], row["outcome_at"], row["setup_id"]))


def _refresh_model(rows: list[dict], model_path: Path) -> tuple[str, str | None]:
    candidates = [row for row in rows if row["role"] == "candidate"]
    if len(candidates) < 30 or len({row["win"] for row in candidates}) < 2:
        return "skipped_insufficient_labeled_setups", None
    features = [{key: value for key, value in row.items()
                 if key in _MODEL_FEATURES and isinstance(value, (int, float))}
                | {"win": row["win"], "realized_r": row["realized_r"]}
                for row in candidates]
    try:
        model = SetupEdgeModel().fit(features)
        temp_path = model_path.with_suffix(model_path.suffix + ".tmp")
        model.save(temp_path)
        temp_path.replace(model_path)
    except (ImportError, ValueError, OSError) as exc:
        return "training_failed", str(exc)
    return "trained", None


def run_nightly_lab(*, exporter, state_dir: str | Path = "fund_state",
                    data_dir: str | Path = "fund_state/exports", labeled_setups: str | Path = "fund_state/labeled_setups.csv",
                    symbols: Iterable[str] = ("EURUSD", "GBPUSD", "XAUUSD", "NAS100", "US30", "SPX500"),
                    simulations: int = 1000) -> dict:
    """Export recent MT5 bars and only train/evaluate from audited labeled rows."""
    state = Path(state_dir)
    state.mkdir(parents=True, exist_ok=True)
    symbols = tuple(dict.fromkeys(symbols))
    run_stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    export_root = Path(data_dir) / run_stamp
    errors: list[str] = []
    export_count = 0
    exported_paths = {}
    try:
        connected = bool(exporter.connect())
    except (OSError, RuntimeError, ConnectionError) as exc:
        connected = False
        errors.append(f"exporter_connect: {type(exc).__name__}")
    if connected:
        for symbol in symbols:
            try:
                paths = exporter.export(symbol, export_root)
                exported_paths[symbol] = paths
                has_bars = False
                for timeframe, path in paths.items():
                    if timeframe in TIMEFRAMES and Path(path).is_file():
                        with Path(path).open(newline="", encoding="utf-8") as stream:
                            has_bars = next(csv.DictReader(stream), None) is not None or has_bars
                export_count += int(has_bars)
                if not has_bars:
                    errors.append(f"{symbol}: no bar data exported")
            except (OSError, RuntimeError, ValueError, ConnectionError) as exc:
                errors.append(f"{symbol}: {type(exc).__name__}")
    else:
        errors.append("MT5 exporter unavailable; no bars exported")
    try:
        exporter.close()
    except (OSError, RuntimeError, ConnectionError) as exc:
        errors.append(f"exporter_close: {type(exc).__name__}")

    replayed, replay_audit = replay_exports(exported_paths)
    errors.extend(replay_audit["errors"])
    replay_path = state / "replayed_setups.csv"
    # Keep simulation provenance separate; never overwrite supplied/audited labels.
    replay_fields = ["candidate", "role", "win", "realized_r", "cost_r", "setup_id",
                     "setup_at", "outcome_at", "score", "atr", "fvg_width", "displacement",
                     "side_long", "label_kind", "outcome_reason", "spread_price",
                     "commission_price", "slippage_price"]
    temporary_labels = replay_path.with_suffix(".csv.tmp")
    with temporary_labels.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=replay_fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows({**row,
            "setup_at": row["setup_at"].isoformat() if isinstance(row.get("setup_at"), datetime) else row.get("setup_at"),
            "outcome_at": row["outcome_at"].isoformat() if isinstance(row.get("outcome_at"), datetime) else row.get("outcome_at")}
            for row in replayed)
    temporary_labels.replace(replay_path)
    label_path = Path(labeled_setups)
    if not label_path.is_file() and replayed:
        label_path = replay_path
    label_error = None
    try:
        rows = _read_labeled_rows(label_path)
    except (OSError, ValueError, csv.Error) as exc:
        rows = []
        label_error = str(exc)
        errors.append(f"labeled_setups: {label_error}")
    candidates: dict[str, dict] = {}
    candidate_rows: dict[str, list[dict]] = {}
    baseline_rows = [row for row in rows if row["role"] == "baseline"]
    neighbor_rows = [row for row in rows if row["role"] == "neighbor"]
    for row in rows:
        if row["role"] == "candidate":
            candidate_rows.setdefault(row["candidate"], []).append(row)
    neighbor_runs = {}
    for row in neighbor_rows:
        key = (str(row.get("parent_candidate", "")).strip(), row["candidate"])
        neighbor_runs.setdefault(key, []).append(row["realized_r"] - 2 * row["cost_r"])
    for name, group in candidate_rows.items():
        costs = [row["cost_r"] for row in group]
        candidates[name] = {
            "trades": [row["realized_r"] for row in group],
            "costs": costs,
            "neighbors": [run for (parent, _), run in neighbor_runs.items() if parent == name],
            "baseline": [row["realized_r"] for row in baseline_rows
                         if str(row.get("parent_candidate", "")).strip() == name],
            "min_sample": 100,
            "walk_forward_splits": 3,
            "simulations": simulations,
        }
    outcomes = run_7gates(candidates, state, simulations=simulations)
    model_path = state / "setup_edge.pkl"
    survivors = {name for name, outcome in outcomes.items() if outcome["survived"]}
    if rows and survivors:
        model_status, model_error = _refresh_model(
            [row for row in rows if row["role"] == "candidate" and row["candidate"] in survivors], model_path)
        if model_error:
            errors.append(f"model_refresh: {model_error}")
    elif rows:
        model_status, model_error = "skipped_no_surviving_candidates", None
    else:
        model_status = "skipped_invalid_labeled_setups" if label_error else "skipped_no_labeled_setups"
        model_error = label_error
        with (state / "graveyard.md").open("a", encoding="utf-8") as stream:
            stream.write("\n- No audited labeled setup records available; no model was retrained.\n")
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "export_dir": str(export_root), "exports_ok": export_count,
        "symbols": list(symbols), "labeled_rows": len(rows),
        "cost_multiplier": 2, "walk_forward_splits": 3,
        "bar_to_label_pipeline": "available_conservative_closed_bar_replay",
        "replayed_rows": len(replayed), "replay_audit": replay_audit,
        "label_source": str(label_path),
        "evaluation_kind": "chronological_return_screen_no_strategy_refit",
        "model_oos_validated": False,
        "limitations": ["Replay labels are historical simulations, not actual fills or live outcomes.",
                        "Replay has no audited baseline/neighbor comparisons and therefore cannot be approved or refresh the active model.",
                        "Replay uses an export-time spread snapshot proxy; zero commission/slippage are unmeasured assumptions.",
                        "Replay uses M5 entries, 12-bar pending expiry and 48-bar exit censoring; no session/news/Shield or live-policy parity is claimed.",
                        "Forward return slices do not refit a strategy or validate model OOS predictions.",
                        "Supplied label provenance is not independently verified."],
        "gates": outcomes, "model_status": model_status,
        "model_error": model_error, "errors": errors,
    }
    report_path = state / "lab_latest.json"
    temporary = report_path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(report, indent=2), encoding="utf-8")
    temporary.replace(report_path)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", default=os.getenv("FUND_STATE_DIR", "fund_state"))
    parser.add_argument("--data-dir", default=os.getenv("FUND_EXPORT_DIR"))
    parser.add_argument("--labeled-setups", default=os.getenv("FUND_LABELED_SETUPS"))
    parser.add_argument("--symbols", nargs="*", default=None)
    parser.add_argument("--simulations", type=int, default=1000)
    args = parser.parse_args(argv)
    from ..shield import AccountRegistry
    from ..bridge.mt5_mcp_client import MT5MCPClient

    accounts_file = Path(os.getenv("PHANTOM_ACCOUNTS_FILE", str(Path(__file__).resolve().parents[2] / "config" / "accounts.toml")))
    registry = AccountRegistry.from_toml(accounts_file)
    symbols = args.symbols or list(registry.all_allowed_symbols)
    client = MT5MCPClient.from_env()
    exporter = MT5Exporter(terminal_path=os.getenv("MT5_TERMINAL_PATH"), mcp_client=client)
    result = run_nightly_lab(exporter=exporter, state_dir=args.state_dir,
                             data_dir=args.data_dir or Path(args.state_dir) / "exports",
                             labeled_setups=args.labeled_setups or Path(args.state_dir) / "labeled_setups.csv", symbols=symbols,
                             simulations=args.simulations)
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
