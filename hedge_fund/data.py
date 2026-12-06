"""Real M15 bars from CSV files only. Missing prices are never filled in."""
from pathlib import Path

import pandas as pd

from research_lab import ROOT, _causal_spreads, add_indicators, load_history


def default_paths(symbol):
    name = symbol.replace(" ", "_")
    return [p for p in (ROOT / f"data/history_2020_2025/{name}_M15_2020_2025.csv",
                        ROOT / f"data/historical_12m/{name}_M15_12M.csv") if p.exists()]


def load(paths):
    frames = [load_history(Path(p)) for p in paths]
    if not frames:
        raise ValueError("no data files found")
    # The 12-month export lacks contract fields; borrow the older export's snapshot (an estimate).
    known = {c: next((f[c].iloc[-1] for f in frames if f[c].iloc[-1] > 0 and (f.tick_value > 0).any()), None)
             for c in ("tick_size", "tick_value")}
    for frame in frames:
        if not (frame.tick_value > 0).any() and known["tick_value"] is not None:
            frame["tick_size"], frame["tick_value"] = known["tick_size"], known["tick_value"]
    columns = ["time", "open", "high", "low", "close", "tick_volume", "spread_points",
               "point_size", "tick_size", "tick_value"]
    data = pd.concat([f[columns] for f in frames]).drop_duplicates("time").sort_values("time").reset_index(drop=True)
    data["spread_points"] = _causal_spreads(data)
    data = add_indicators(data)
    data["ema200"] = data.close.ewm(span=200, adjust=False, min_periods=200).mean()
    return data
