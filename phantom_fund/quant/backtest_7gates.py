"""Conservative seven-gate backtest filter; writes auditable outcomes."""
from __future__ import annotations
import json
import math
from pathlib import Path
from typing import Any, Iterable, Mapping
import random
import statistics

GATE_NAMES = ("reason", "2x_costs", "walk_forward_oos", "neighbor_robustness", "monte_carlo_luck",
              "baseline", "minimum_sample")


def _profit_factor(returns):
    gains = sum(x for x in returns if x > 0); losses = -sum(x for x in returns if x < 0)
    return gains / losses if losses else float("inf") if gains else 0.0


def evaluate_strategy(trades: Iterable[float], *, cost_per_trade: float = 0.0,
                      costs: Iterable[float] | None = None,
                      neighbors: Iterable[Iterable[float]] = (), baseline: Iterable[float] = (),
                      min_sample: int = 100, seed: int = 17, simulations: int = 1000,
                      walk_forward_splits: int = 3) -> dict:
    values = [float(x) for x in trades]
    neighbor_runs = [[float(x) for x in run] for run in neighbors]
    base = [float(x) for x in baseline]
    if any(not math.isfinite(x) for run in [values, base, *neighbor_runs] for x in run):
        raise ValueError("returns must be finite")
    if any(not isinstance(x, int) or isinstance(x, bool) or x < 1
           for x in (min_sample, simulations, walk_forward_splits)):
        raise ValueError("sample, simulation and split counts must be positive integers")
    if not math.isfinite(cost_per_trade) or cost_per_trade < 0:
        raise ValueError("cost_per_trade must be finite and nonnegative")
    n = len(values)
    gates = {}
    gates["minimum_sample"] = n >= min_sample
    gates["reason"] = bool(values) and statistics.mean(values) > 0
    trade_costs = [float(x) for x in costs] if costs is not None else [float(cost_per_trade)] * n
    if len(trade_costs) != n:
        raise ValueError("one cost per trade is required")
    if any(not math.isfinite(x) or x < 0 for x in trade_costs):
        raise ValueError("trade costs must be finite and nonnegative")
    costly = [x - 2 * cost for x, cost in zip(values, trade_costs)]
    gates["2x_costs"] = bool(costly) and statistics.mean(costly) > 0 and _profit_factor(costly) > 1
    min_test = max(3, min_sample // max(1, walk_forward_splits * 5))
    initial_train = n // 2
    remaining = n - initial_train
    fold_count = min(max(1, walk_forward_splits), max(0, remaining) // min_test)
    fold_rows = []
    if fold_count:
        for fold in range(fold_count):
            start = initial_train + fold * remaining // fold_count
            end = initial_train + (fold + 1) * remaining // fold_count
            test = costly[start:end]
            fold_rows.append({"train_end": start, "test_start": start, "test_end": end,
                              "trades": len(test), "mean_r": statistics.mean(test) if test else 0,
                              "profit_factor": _profit_factor(test)})
    gates["walk_forward_oos"] = bool(fold_rows) and all(
        row["trades"] >= min_test and row["mean_r"] > 0 and row["profit_factor"] > 1
        for row in fold_rows
    )
    neighbor_pfs = [_profit_factor([x - 2 * cost_per_trade for x in run]) for run in neighbor_runs]
    gates["neighbor_robustness"] = bool(neighbor_pfs) and sum(x > 1 for x in neighbor_pfs) / len(neighbor_pfs) >= .7
    rng = random.Random(seed)
    positive = 0
    for _ in range(max(1, simulations)):
        sample = [rng.choice(costly) for _ in costly] if costly else []
        if sample and sum(sample) > 0: positive += 1
    gates["monte_carlo_luck"] = bool(values) and positive / max(1, simulations) >= .9
    gates["baseline"] = bool(base) and (sum(costly) / max(1, len(costly))) > (sum(base) / len(base))
    return {"survived": all(gates.values()), "gates": gates, "metrics": {"trades": n, "mean_r": statistics.mean(values) if values else 0,
            "2x_cost_mean_r": statistics.mean(costly) if costly else 0, "profit_factor": _profit_factor(costly),
            "oos_trades": sum(row["trades"] for row in fold_rows), "walk_forward_folds": fold_rows,
            "neighbor_profit_factors": neighbor_pfs, "monte_carlo_positive_fraction": positive / max(1, simulations)}}


def _json_safe(value: Any) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_json_safe(item) for item in value]
    return value


def run_7gates(candidates: Mapping[str, Mapping], state_dir: str | Path = "fund_state", **defaults) -> dict[str, dict]:
    state = Path(state_dir); state.mkdir(parents=True, exist_ok=True)
    outcomes = {name: _json_safe(evaluate_strategy(**{**defaults, **params})) for name, params in candidates.items()}
    survivors = [n for n, x in outcomes.items() if x["survived"]]
    failures = {n: [gate for gate, passed in x["gates"].items() if not passed] for n, x in outcomes.items() if not x["survived"]}
    (state / "shortlist.md").write_text("# 7-Gate Shortlist\n\n" + ("\n".join(f"- {n}" for n in survivors) or "No survivors."), encoding="utf-8")
    (state / "graveyard.md").write_text("# 7-Gate Graveyard\n\n" + ("\n".join(f"- {n}: {', '.join(g)}" for n, g in failures.items()) or "No failed candidates."), encoding="utf-8")
    (state / "7gates.json").write_text(json.dumps(outcomes, indent=2, allow_nan=False), encoding="utf-8")
    return outcomes
