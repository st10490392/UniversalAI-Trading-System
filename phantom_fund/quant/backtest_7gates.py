"""Conservative seven-gate backtest filter; writes auditable outcomes."""
from __future__ import annotations
import json
from pathlib import Path
from typing import Iterable, Mapping
import random
import statistics

GATE_NAMES = ("reason", "2x_costs", "walk_forward_oos", "neighbor_robustness", "monte_carlo_luck",
              "baseline", "minimum_sample")


def _profit_factor(returns):
    gains = sum(x for x in returns if x > 0); losses = -sum(x for x in returns if x < 0)
    return gains / losses if losses else float("inf") if gains else 0.0


def evaluate_strategy(trades: Iterable[float], *, cost_per_trade: float = 0.0,
                      neighbors: Iterable[Iterable[float]] = (), baseline: Iterable[float] = (),
                      min_sample: int = 100, seed: int = 17, simulations: int = 1000) -> dict:
    values = [float(x) for x in trades]
    n = len(values)
    gates = {}
    gates["minimum_sample"] = n >= min_sample
    gates["reason"] = bool(values) and statistics.mean(values) > 0
    costly = [x - 2 * cost_per_trade for x in values]
    gates["2x_costs"] = bool(costly) and statistics.mean(costly) > 0 and _profit_factor(costly) > 1
    split = max(1, int(n * .7))
    oos = values[split:]
    gates["walk_forward_oos"] = len(oos) >= max(10, min_sample // 5) and statistics.mean(oos) > 0 and _profit_factor(oos) > 1
    neighbor_pfs = [_profit_factor([float(x) - 2 * cost_per_trade for x in run]) for run in neighbors]
    gates["neighbor_robustness"] = bool(neighbor_pfs) and sum(x > 1 for x in neighbor_pfs) / len(neighbor_pfs) >= .7
    rng = random.Random(seed)
    positive = 0
    for _ in range(max(1, simulations)):
        sample = [rng.choice(values) for _ in values] if values else []
        if sample and sum(sample) > 0: positive += 1
    gates["monte_carlo_luck"] = bool(values) and positive / max(1, simulations) >= .9
    base = [float(x) for x in baseline]
    gates["baseline"] = bool(base) and (sum(costly) / max(1, len(costly))) > (sum(base) / len(base))
    return {"survived": all(gates.values()), "gates": gates, "metrics": {"trades": n, "mean_r": statistics.mean(values) if values else 0,
            "2x_cost_mean_r": statistics.mean(costly) if costly else 0, "profit_factor": _profit_factor(costly),
            "oos_trades": len(oos), "neighbor_profit_factors": neighbor_pfs, "monte_carlo_positive_fraction": positive / max(1, simulations)}}


def run_7gates(candidates: Mapping[str, Mapping], state_dir: str | Path = "fund_state", **defaults) -> dict[str, dict]:
    state = Path(state_dir); state.mkdir(parents=True, exist_ok=True)
    outcomes = {name: evaluate_strategy(**{**defaults, **params}) for name, params in candidates.items()}
    survivors = [n for n, x in outcomes.items() if x["survived"]]
    failures = {n: [gate for gate, passed in x["gates"].items() if not passed] for n, x in outcomes.items() if not x["survived"]}
    (state / "shortlist.md").write_text("# 7-Gate Shortlist\n\n" + ("\n".join(f"- {n}" for n in survivors) or "No survivors."), encoding="utf-8")
    (state / "graveyard.md").write_text("# 7-Gate Graveyard\n\n" + ("\n".join(f"- {n}: {', '.join(g)}" for n, g in failures.items()) or "No failed candidates."), encoding="utf-8")
    (state / "7gates.json").write_text(json.dumps(outcomes, indent=2), encoding="utf-8")
    return outcomes
