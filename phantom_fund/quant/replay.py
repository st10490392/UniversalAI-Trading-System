"""Offline, closed-bar LSDF replay. Simulated labels are NEVER live outcomes.

Orders activate after FVG close. Bid OHLC is used for midpoint touch fills;
spread is charged separately in R (no double charge in execution prices).
Unknown intrabar ordering resolves against the strategy: stops before targets,
no target credit on the fill bar, stop gaps at the worse open. Pending orders
expire after 12 bars; filled trades without an exit in 48 bars are censored.
No fabricated baseline/neighbor returns or implicit approval is provided.
"""
from __future__ import annotations

import csv
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Mapping, Sequence

from ..strategy.lsdf_engine import (
    Candle, atr, detect_setups, equal_level_pools, previous_day_pools,
)

DURATIONS = {"M5": 300, "M15": 900, "H1": 3600, "H4": 14400, "D1": 86400}
MODEL_FEATURES = frozenset({"score", "atr", "fvg_width", "displacement", "side_long"})


def replay_bars(symbol: str, frames: Mapping[str, Sequence[Candle]], *,
                spread_price: float, min_score: float = 8.0,
                as_of: datetime | None = None, commission_price: float = 0.0,
                slippage_price: float = 0.0,
                related_frames: Mapping[str, Mapping[str, Sequence[Candle]]] | None = None) -> list[dict]:
    """Return resolved, nonoverlapping M5 setups using only as-of closed bars.

    Costs must be supplied explicitly in price units. Zero commission/slippage
    are unmeasured assumptions, NOT evidence of free execution. Fixed M5 and
    conservative TTL/horizon are research assumptions, not live-policy parity.
    HTF/peer absence supplies no invented alignment or divergence evidence.
    """
    if any(not math.isfinite(x) or x < 0 for x in
           (spread_price, commission_price, slippage_price, min_score)):
        raise ValueError("costs and score must be finite and nonnegative")
    if spread_price <= 0:
        raise ValueError("positive explicit spread assumption required")
    as_of = as_of or datetime.now(timezone.utc)
    if as_of.tzinfo is None:
        raise ValueError("timezone required")
    closed = {}
    for tf, source in frames.items():
        if tf not in DURATIONS:
            continue
        ordered = list(source)
        for i, bar in enumerate(ordered):
            if bar.time.tzinfo is None or not all(math.isfinite(x) for x in
                    (bar.open, bar.high, bar.low, bar.close)):
                raise ValueError("finite OHLC and timezone required")
            if i and bar.time <= ordered[i-1].time:
                raise ValueError("bars must have unique increasing timestamps")
        closed[tf] = [b for b in ordered if b.time + timedelta(seconds=DURATIONS[tf]) <= as_of]
    bars = closed.get("M5", [])
    result = []
    occupied_until = -1
    seen = set()
    for i in range(20, len(bars)-1):
        if i <= occupied_until:
            continue
        setup_at = bars[i].time + timedelta(minutes=5)
        # Pools predate every possible sweep in the last four candles.
        history = bars[:i-3]
        pools = equal_level_pools(history, max(atr(history)[-1] * .05, 1e-12))
        pools += previous_day_pools(history)
        offset = max(0, i-31)
        window = bars[offset:i+1]
        htf = {tf: [b for b in source if b.time + timedelta(seconds=DURATIONS[tf]) <= setup_at]
               for tf, source in closed.items() if tf != "M5"}
        related = {peer: [b for b in source.get("M5", ())
                          if b.time + timedelta(minutes=5) <= setup_at]
                   for peer, source in (related_frames or {}).items() if peer != symbol}
        # SMT must describe the same closed M5 bar, not a stale peer session.
        related = {peer: source for peer, source in related.items()
                   if source and source[-1].time == bars[i].time}
        related_pools = {peer: equal_level_pools(source[:-4], max(atr(source[:-4])[-1] * .05, 1e-12))
                         for peer, source in related.items() if len(source) > 4}
        setups = detect_setups(symbol, window, pools, htf=htf,
                               related=related, related_pools=related_pools)
        for setup in setups:
            if setup.fvg_index != len(window)-1 or setup.sweep_index < len(window)-4 or setup.score < min_score:
                continue
            identity = f"lsdf_replay_v1:{symbol}:M5:{setup.side}:{window[setup.sweep_index].time.isoformat()}:{bars[i].time.isoformat()}"
            if identity in seen:
                continue
            seen.add(identity)
            filled = False
            exit_index = None
            risk = setup.risk
            direction = 1 if setup.side == "long" else -1
            for j in range(i+1, min(len(bars), i+49)):
                bar = bars[j]
                new_fill = False
                if not filled:
                    if j > i+12:
                        break
                    # No favorable gap improvement: fill at the limit midpoint.
                    filled = bar.low <= setup.entry if direction == 1 else bar.high >= setup.entry
                    if not filled:
                        continue
                    new_fill = True
                stopped = bar.low <= setup.stop_loss if direction == 1 else bar.high >= setup.stop_loss
                target = bar.high >= setup.take_profit if direction == 1 else bar.low <= setup.take_profit
                if stopped:
                    exit_price = min(setup.stop_loss, bar.open) if direction == 1 else max(setup.stop_loss, bar.open)
                    reason = "stop_first"
                elif target and not new_fill:
                    exit_price, reason = setup.take_profit, "target"
                else:
                    continue
                exit_index = j
                break
            if exit_index is None:
                # Include censoring in occupancy; never relabel open trades losses.
                occupied_until = min(len(bars)-1, i+(48 if filled else 12))
                break
            occupied_until = exit_index
            cost_r = (spread_price + commission_price + slippage_price) / risk
            gross_r = direction * (exit_price - setup.entry) / risk
            displacement = window[setup.fvg_index-1]
            features = {"score": setup.score, "atr": setup.atr,
                        "fvg_width": setup.fvg_high-setup.fvg_low,
                        "displacement": abs(displacement.close-displacement.open)/setup.atr,
                        "side_long": float(direction == 1)}
            result.append({"candidate": f"lsdf_replay_v1_{symbol}", "role": "candidate",
                "setup_id": identity, "setup_at": setup_at,
                "outcome_at": bars[exit_index].time + timedelta(minutes=5),
                "win": gross_r-cost_r > 0, "realized_r": gross_r, "cost_r": cost_r,
                "features": features, **features, "label_kind": "historical_simulation_not_live",
                "outcome_reason": reason, "spread_price": spread_price,
                "commission_price": commission_price, "slippage_price": slippage_price})
            break
    return result


def replay_exports(exports: Mapping[str, Mapping[str, str | Path]], *, min_score: float = 8.0) -> tuple[list[dict], dict]:
    """Read real MT5 CSV schema; refuse unknown spread instead of inventing costs.

    Exporter does not guarantee a point size or historical commission. Its
    contract spread is a disclosed snapshot proxy, never called historical.
    Missing/invalid symbols are reported independently. Comparisons remain
    unavailable: this candidate-only replay cannot pass all seven gates.
    """
    frames = {}
    costs = {}
    errors = []
    for symbol, paths in exports.items():
        try:
            symbol_frames = {}
            for tf, path in paths.items():
                if tf not in DURATIONS or not Path(path).is_file():
                    continue
                with Path(path).open(newline="", encoding="utf-8") as stream:
                    candles = []
                    for raw in csv.DictReader(stream):
                        try:
                            stamp = datetime.fromtimestamp(float(raw["time"]), timezone.utc)
                        except ValueError:
                            stamp = datetime.fromisoformat(raw["time"].replace("Z", "+00:00"))
                        candle = Candle(stamp, *(float(raw[key]) for key in ("open", "high", "low", "close")))
                        if stamp.tzinfo is None or not all(math.isfinite(x) for x in
                                (candle.open, candle.high, candle.low, candle.close)):
                            raise ValueError("finite OHLC and timezone required")
                        if candles and stamp <= candles[-1].time:
                            raise ValueError("bars must have unique increasing timestamps")
                        candles.append(candle)
                    symbol_frames[tf] = candles
            with Path(paths["contract"]).open(newline="", encoding="utf-8") as stream:
                spec = next(csv.DictReader(stream))
            spread = float(spec["spread"])
            if not math.isfinite(spread) or spread <= 0:
                raise ValueError("missing positive snapshot spread")
            frames[symbol], costs[symbol] = symbol_frames, spread
        except (OSError, KeyError, ValueError, TypeError, OverflowError, StopIteration, csv.Error) as exc:
            errors.append(f"{symbol}: replay input rejected ({type(exc).__name__})")
    rows = []
    for symbol, source in frames.items():
        try:
            rows.extend(replay_bars(symbol, source, spread_price=costs[symbol], min_score=min_score,
                                    related_frames=frames))
        except ValueError as exc:
            errors.append(f"{symbol}: {exc}")
    return sorted(rows, key=lambda row: (row["setup_at"], row["setup_id"])), {
        "spread_source": "export_contract_snapshot_proxy_not_historical",
        "commission_price": 0.0, "slippage_price": 0.0,
        "cost_limitation": "Zero commission/slippage are unmeasured assumptions; snapshot spread is not historical spread.",
        "baseline_available": False, "neighbor_available": False,
        "label_kind": "historical_simulation_not_live", "errors": errors,
        "symbols_loaded": sorted(frames), "resolved_labels": len(rows)}
