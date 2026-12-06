"""Scout: exact rules, each with a stated reason it might work. Signals use closed bars only."""
from itertools import product

import numpy as np


def _breakout(d, lookback, atr_ratio):
    high = d.high.shift().rolling(lookback).max()
    low = d.low.shift().rolling(lookback).min()
    active = d.atr_ratio > atr_ratio
    slope = d.ema200.diff(5)
    long = active & (d.close > high) & (d.close > d.ema200) & (slope > 0)
    short = active & (d.close < low) & (d.close < d.ema200) & (slope < 0)
    side = np.select([long, short], [1, -1], 0)
    return side, d.close.to_numpy() - side * d.atr14.to_numpy()


def _sweep(d, lookback):
    high = d.high.shift().rolling(lookback).max()
    low = d.low.shift().rolling(lookback).min()
    long = (d.low < low) & (d.close > low) & (d.close > d.open)
    short = (d.high > high) & (d.close < high) & (d.close < d.open)
    side = np.select([long & ~short, short & ~long], [1, -1], 0)
    stop = np.where(side > 0, d.low - .2 * d.atr14, d.high + .2 * d.atr14)
    return side, stop


def _grid(**axes):
    return [dict(zip(axes, values)) for values in product(*axes.values())]


STRATEGIES = {
    "ny_breakout": {
        "reason": "Hypothesis: when US trading opens, a break in the trend direction keeps going because "
                  "traders positioned against it are stopped out. They are the losing side.",
        "window": (13 * 60 + 15, 16 * 60), "signals": _breakout,
        "grid": _grid(lookback=(3, 4, 6), atr_ratio=(1.0, 1.05, 1.15), rr=(2.0, 3.0))},
    "london_breakout": {
        "reason": "Hypothesis: London liquidity extends the overnight break in the trend direction, "
                  "at the expense of traders fading the Asian range.",
        "window": (7 * 60 + 15, 10 * 60), "signals": _breakout,
        "grid": _grid(lookback=(3, 4, 6), atr_ratio=(1.0, 1.05, 1.15), rr=(2.0, 3.0))},
    "sweep_reclaim": {
        "reason": "Hypothesis: a poke beyond a recent extreme that closes back inside traps breakout "
                  "traders, who then exit against their position.",
        "window": (7 * 60 + 15, 16 * 60), "signals": _sweep,
        "grid": _grid(lookback=(12, 24, 48), rr=(2.0, 3.0))},
}


def signals(name, data, params):
    return STRATEGIES[name]["signals"](data, **{k: v for k, v in params.items() if k != "rr"})


def entry_mask(name, data):
    """True where the NEXT bar opens inside the strategy's UTC window on a weekday."""
    start, end = STRATEGIES[name]["window"]
    nxt = data.time + np.timedelta64(15, "m")
    minute = nxt.dt.hour * 60 + nxt.dt.minute
    return ((minute >= start) & (minute < end) & (nxt.dt.weekday < 5)).to_numpy()
