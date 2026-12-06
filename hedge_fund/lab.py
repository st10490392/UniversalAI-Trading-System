"""Lab: run every idea through the 7 gates. A gate that cannot be computed counts as failed."""
import math
from statistics import NormalDist

import numpy as np
import pandas as pd

from research_lab import _trade_one
from walkforward_standard import execution_columns

from .strategies import STRATEGIES, entry_mask, signals

SLICE_BARS = 96
NORMAL = NormalDist()


class Market:
    """Precomputed arrays shared by every simulation."""

    def __init__(self, data, cost=1.0, slippage=2.0):
        self.data, self.cost, self.slippage = data, cost, slippage * cost
        self.columns = execution_columns(data, data.spread_points * cost)
        self.time = data.time
        step = data.time.diff().dt.total_seconds().to_numpy()
        self.next_ok = np.r_[step[1:] == 900, False]
        # Each trade must close by the last bar before 21:00 UTC on its own day.
        day = data.time.dt.date.to_numpy()
        hour = data.time.dt.hour.to_numpy()
        self.flat = np.zeros(len(data), dtype=int)
        end = 0
        for i in range(len(data) - 1, -1, -1):
            if hour[i] < 21:
                if i == len(data) - 1 or day[i + 1] != day[i] or hour[i + 1] >= 21:
                    end = i + 1
                self.flat[i] = end

    def run(self, sides, stops, rr, mask):
        """One position at a time, one trade per UTC day, entry at the next bar's open."""
        trades, used_days = [], set()
        for i in np.flatnonzero((sides != 0) & mask & self.next_ok):
            end = self.flat[i + 1]
            day = self.time.iloc[i + 1].date()
            if day in used_days or end <= i + 1 or self.time.iloc[end - 1].date() != day:
                continue
            trade = _trade_one(self.columns, int(i), int(sides[i]), float(stops[i]), np.nan, breakeven=False,
                               commission_per_lot=7 * self.cost, commission_points=self.cost,
                               slippage_points=self.slippage, end_idx=int(end), horizon=SLICE_BARS,
                               absolute_stop=True, reward_risk=rr)
            if trade:
                trade["side"] = int(sides[i])
                fill = self.data.open.iloc[i + 1]
                trade["stop_atr"] = float(abs(fill - stops[i]) / self.data.atr14.iloc[i])
                trades.append(trade)
                used_days.add(day)
        return trades


def returns(trades):
    return np.array([t["r"] for t in trades], dtype=float)


def profit_factor(r):
    losses = -r[r < 0].sum()
    return float(r[r > 0].sum() / losses) if losses > 0 else 0.0


def drawdown_pct(r, risk_pct):
    equity = np.cumprod(np.maximum(0, 1 + r * risk_pct / 100))
    if not len(equity):
        return 0.0
    peak = np.maximum.accumulate(np.maximum(equity, 1))
    return float(((peak - equity) / peak).max() * 100)


def total_return_pct(r, risk_pct):
    return float((np.prod(np.maximum(0, 1 + r * risk_pct / 100)) - 1) * 100)


def deflated_sharpe(r, trial_sharpes):
    """Bailey and Lopez de Prado: probability the Sharpe beats the best expected from luck."""
    n, trials = len(r), len(trial_sharpes)
    if n < 30 or trials < 2 or r.std(ddof=1) == 0:
        return 0.0
    sharpe = r.mean() / r.std(ddof=1)
    z = (r - r.mean()) / r.std(ddof=0)
    skew, kurt = float((z ** 3).mean()), float((z ** 4).mean())
    gamma = 0.5772156649015329
    expected_max = np.std(trial_sharpes, ddof=1) * (
        (1 - gamma) * NORMAL.inv_cdf(1 - 1 / trials) + gamma * NORMAL.inv_cdf(1 - 1 / (trials * math.e)))
    spread = math.sqrt(max(1e-12, 1 - skew * sharpe + (kurt - 1) / 4 * sharpe ** 2))
    return float(NORMAL.cdf((sharpe - expected_max) * math.sqrt(n - 1) / spread))


def walk_forward_windows(times, train_months, test_months):
    start = times.iloc[0].normalize() + pd.offsets.MonthBegin(1)
    last = times.iloc[-1]
    while True:
        test_start = start + pd.DateOffset(months=train_months)
        test_end = test_start + pd.DateOffset(months=test_months)
        if test_start >= last:
            return
        yield start, test_start, test_end
        start += pd.DateOffset(months=test_months)


def regimes(data):
    """Label each date using only earlier days' closes against a 50-day average."""
    daily = data.set_index("time").close.resample("1D").last().dropna()
    average = daily.rolling(50).mean()
    label = np.select([(daily > average) & (average > average.shift(5)),
                       (daily < average) & (average < average.shift(5))], ["bull", "bear"], "chop")
    return pd.Series(label, index=daily.index.date).shift(1).fillna("unknown")


def evaluate(name, data, book, trial_sharpes, cache):
    """Gates for one strategy family. Parameters are chosen on training data only."""
    lab, risk_pct = book["lab"], book["risk"]["risk_per_trade_pct"]
    spec = STRATEGIES[name]
    grid = spec["grid"]
    base, stress = cache[name]
    times = data.time
    stamp = lambda trades: pd.DatetimeIndex([t["time"] for t in trades])

    oos, oos_stress, chosen, picks = [], [], [], []
    for train_start, test_start, test_end in walk_forward_windows(times, lab["train_months"], lab["test_months"]):
        scores = []
        for trades in base:
            r = returns([t for t, at in zip(trades, stamp(trades)) if train_start <= at < test_start])
            scores.append(r.mean() if len(r) >= 30 else -np.inf)
        best = int(np.argmax(scores))
        if not np.isfinite(scores[best]):
            continue
        for source, sink in ((base[best], oos), (stress[best], oos_stress)):
            sink.extend(t for t, at in zip(source, stamp(source)) if test_start <= at < test_end)
        chosen.append((best, test_start, test_end))
        picks.append(grid[best])

    r, rs = returns(oos), returns(oos_stress)
    gates = {}
    gates["1_reason"] = (bool(spec["reason"]), "written down; whether it is TRUE is for you to judge")
    gates["2_costs"] = (len(rs) > 0 and rs.sum() > 0,
                        f"at {lab['cost_multiplier']:g}x costs: avg {rs.mean() if len(rs) else 0:+.3f}R, "
                        f"PF {profit_factor(rs):.2f}")
    gates["3_out_of_sample"] = (len(r) > 0 and r.sum() > 0,
                                f"{len(chosen)} windows: avg {r.mean() if len(r) else 0:+.3f}R, "
                                f"PF {profit_factor(r):.2f}")

    # Neighbours: every parameter set over the combined test period.
    span = [(s, e) for _, s, e in chosen]
    inside = lambda trades: returns([t for t, at in zip(trades, stamp(trades))
                                     if any(s <= at < e for s, e in span)])
    share = float(np.mean([inside(t).sum() > 0 for t in base])) if span else 0.0
    labels = regimes(data)
    by_regime = {k: returns([t for t, at in zip(oos, stamp(oos)) if labels.get(at.date()) == k])
                 for k in ("bull", "bear", "chop")}
    detail = ", ".join(f"{k} {v.mean() if len(v) else 0:+.2f}R/{len(v)}" for k, v in by_regime.items())
    robust = share >= .7 and all(len(v) >= 10 and v.sum() > 0 for v in by_regime.values())
    gates["4_robustness"] = (robust, f"{share:.0%} of neighbours profitable; {detail}")

    rng = np.random.default_rng(lab["seed"])
    p95 = float(np.percentile([drawdown_pct(rng.permutation(r), risk_pct)
                               for _ in range(lab["monte_carlo_runs"])], 95)) if len(r) else 100.0
    dsr = deflated_sharpe(r, trial_sharpes)
    gates["5_luck"] = (len(r) > 0 and p95 <= lab["max_drawdown_pct"] and dsr >= .95,
                       f"worst-5% drawdown {p95:.1f}% at {risk_pct:g}% risk; deflated Sharpe {dsr:.2f} "
                       f"(needs 0.95, {len(trial_sharpes)} variants tried)")

    gates["6_baseline"] = baseline_gate(name, data, book, oos, chosen)
    gates["7_sample"] = (len(r) >= lab["min_oos_trades"], f"{len(r)} out-of-sample trades")
    return {"strategy": name, "gates": gates, "passed": all(ok for ok, _ in gates.values()),
            "oos_trades": len(r), "avg_r": float(r.mean()) if len(r) else 0.0,
            "latest_params": picks[-1] if picks else None}


def baseline_gate(name, data, book, oos, chosen):
    """Compare return per unit of drawdown with buy-and-hold, and mean R with random entries."""
    lab, risk_pct = book["lab"], book["risk"]["risk_per_trade_pct"]
    if not oos:
        return False, "no trades"
    market = Market(data, 1.0, lab["slippage_points"])
    mask = entry_mask(name, data)
    atr = data.atr14.to_numpy()
    typical_stop = float(np.nanmedian([t["stop_atr"] for t in oos]))
    long_share = float(np.mean([t["side"] > 0 for t in oos]))
    pools = []
    for best, start, end in chosen:
        where = np.flatnonzero(mask & ((data.time >= start) & (data.time < end)).to_numpy()
                               & market.next_ok & np.isfinite(atr))
        wanted = sum(start <= pd.Timestamp(t["time"]) < end for t in oos)
        pools.append((where, wanted, STRATEGIES[name]["grid"][best]["rr"]))
    rng = np.random.default_rng(lab["seed"])
    means = []
    for _ in range(lab["random_baseline_runs"]):
        sample = []
        for where, wanted, rr in pools:
            if not wanted or not len(where):
                continue
            picked = rng.choice(where, min(wanted, len(where)), replace=False)
            sides = np.zeros(len(data), dtype=int)
            sides[picked] = np.where(rng.random(len(picked)) < long_share, 1, -1)
            stops = data.close.to_numpy() - sides * typical_stop * atr
            sample += market.run(sides, stops, rr, sides != 0)
        means.append(returns(sample).mean() if sample else 0.0)
    r = returns(oos)
    random95 = float(np.percentile(means, 95))
    held = data[(data.time >= chosen[0][1]) & (data.time < chosen[-1][2])].close.to_numpy()
    hold_return = (held[-1] / held[0] - 1) * 100
    peak = np.maximum.accumulate(held)
    hold_dd = ((peak - held) / peak).max() * 100
    mine = total_return_pct(r, risk_pct) / max(drawdown_pct(r, risk_pct), 1e-9)
    hold = hold_return / max(hold_dd, 1e-9)
    return (r.mean() > random95 and mine > hold,
            f"strategy {r.mean():+.3f}R vs random 95th pct {random95:+.3f}R; return/drawdown "
            f"{mine:.2f} vs buy-and-hold {hold:.2f} (hold {hold_return:+.0f}%, DD {hold_dd:.0f}%)")


def research(data, book, names=None):
    """Simulate every variant once, then judge each family. All variants count towards the luck check."""
    lab = book["lab"]
    normal = Market(data, 1.0, lab["slippage_points"])
    costly = Market(data, lab["cost_multiplier"], lab["slippage_points"])
    cache, sharpes = {}, []
    for name, spec in STRATEGIES.items():
        mask = entry_mask(name, data)
        base, stress = [], []
        for params in spec["grid"]:
            sides, stops = signals(name, data, params)
            base.append(normal.run(sides, stops, params["rr"], mask))
            stress.append(costly.run(sides, stops, params["rr"], mask))
            r = returns(base[-1])
            sharpes.append(r.mean() / r.std(ddof=1) if len(r) > 1 and r.std(ddof=1) > 0 else 0.0)
        cache[name] = (base, stress)
    return [evaluate(name, data, book, sharpes, cache) for name in (names or STRATEGIES)]
