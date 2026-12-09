"""Deterministic Liquidity Sweep → Displacement → FVG Retest engine."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, time
from typing import Iterable, Mapping, Sequence
from zoneinfo import ZoneInfo

SYMBOLS = ("EURUSD", "GBPUSD", "XAUUSD", "NAS100", "US30", "SPX500")
TIMEFRAMES = ("D1", "H4", "H1", "M15", "M5")


@dataclass(frozen=True)
class Candle:
    time: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0

    def __post_init__(self):
        if not isinstance(self.time, datetime) or self.time.tzinfo is None or self.time.utcoffset() is None:
            raise ValueError("candle timestamp must be timezone-aware")
        if not all(map(lambda x: isinstance(x, (int, float)), (self.open, self.high, self.low, self.close))):
            raise ValueError("OHLC values must be numeric")
        if self.high < max(self.open, self.close, self.low) or self.low > min(self.open, self.close, self.high):
            raise ValueError("invalid OHLC range")


@dataclass(frozen=True)
class LiquidityPool:
    name: str
    price: float
    kind: str = "external"
    time: datetime | None = None


@dataclass(frozen=True)
class Setup:
    symbol: str
    timeframe: str
    side: str
    pool: str
    sweep_index: int
    fvg_index: int
    fvg_low: float
    fvg_high: float
    entry: float
    stop_loss: float
    take_profit: float
    atr: float
    score: float = 0.0
    reasons: tuple[str, ...] = field(default_factory=tuple)

    @property
    def risk(self) -> float:
        return abs(self.entry - self.stop_loss)

    @property
    def signal_id(self) -> str:
        return f"{self.symbol}:{self.timeframe}:{self.side}:{self.sweep_index}:{self.fvg_index}"


def normalize_symbol(symbol: str, broker_suffix: str = "") -> str:
    """Remove a configured broker suffix and validate the underlying symbol."""
    if not broker_suffix:
        broker_suffix = next((symbol[len(base):] for base in SYMBOLS if symbol.startswith(base) and symbol[len(base):] in ("", ".m", "m", ".raw")), "")
    base = symbol[:-len(broker_suffix)] if broker_suffix and symbol.endswith(broker_suffix) else symbol
    if base not in SYMBOLS:
        raise ValueError(f"unsupported symbol: {symbol}")
    return base


def atr(candles: Sequence[Candle], period: int = 14) -> list[float]:
    if period < 1:
        raise ValueError("period must be positive")
    tr = []
    previous = None
    for c in candles:
        tr.append(max(c.high - c.low, abs(c.high - previous), abs(c.low - previous)) if previous is not None else c.high - c.low)
        previous = c.close
    return [sum(tr[max(0, i - period + 1):i + 1]) / min(period, i + 1) for i in range(len(tr))]


def session_pools(candles: Sequence[Candle], session: str, timezone: str, start: time, end: time) -> list[LiquidityPool]:
    tz = ZoneInfo(timezone)
    groups: dict[object, list[Candle]] = {}
    for c in candles:
        local = c.time.astimezone(tz)
        if start <= local.time().replace(tzinfo=None) < end:
            groups.setdefault(local.date(), []).append(c)
    out = []
    for day, bars in groups.items():
        out.extend((LiquidityPool(f"{session}_HIGH", max(x.high for x in bars), "high"),
                    LiquidityPool(f"{session}_LOW", min(x.low for x in bars), "low")))
    return out


def tracked_session_pools(candles: Sequence[Candle]) -> list[LiquidityPool]:
    """Map Asian and London pools in Johannesburg time and NY opening range."""
    return (session_pools(candles, "ASIAN", "Africa/Johannesburg", time(0), time(9)) +
            session_pools(candles, "LONDON", "Africa/Johannesburg", time(9), time(12)) +
            session_pools(candles, "NYSE_OR", "America/New_York", time(9, 30), time(11)))


def previous_day_pools(candles: Sequence[Candle], timezone: str = "Africa/Johannesburg") -> list[LiquidityPool]:
    grouped: dict[object, list[Candle]] = {}
    tz = ZoneInfo(timezone)
    for c in candles:
        grouped.setdefault(c.time.astimezone(tz).date(), []).append(c)
    days = sorted(grouped)
    if len(days) < 2:
        return []
    bars = grouped[days[-2]]
    return [LiquidityPool("PDH", max(c.high for c in bars), "high"), LiquidityPool("PDL", min(c.low for c in bars), "low")]


def equal_level_pools(candles: Sequence[Candle], tolerance: float, lookback: int = 80, min_touches: int = 2) -> list[LiquidityPool]:
    if tolerance <= 0 or min_touches < 2:
        return []
    bars = candles[-lookback:]
    levels: list[LiquidityPool] = []
    for kind, values, label in (("high", [c.high for c in bars], "BSL"), ("low", [c.low for c in bars], "SSL")):
        clusters: list[list[float]] = []
        for value in values:
            cluster = next((x for x in clusters if abs(sum(x) / len(x) - value) <= tolerance), None)
            if cluster is None:
                clusters.append([value])
            else:
                cluster.append(value)
        levels.extend(LiquidityPool(label, sum(x) / len(x), kind) for x in clusters if len(x) >= min_touches)
    return levels


def _trend_direction(bars: Sequence[Candle]) -> str:
    if len(bars) < 3:
        return "neutral"
    closes = [c.close for c in bars[-20:]]
    midpoint = sum(closes[:max(1, len(closes)//2)]) / max(1, len(closes)//2)
    recent = sum(closes[len(closes)//2:]) / max(1, len(closes)-len(closes)//2)
    return "bullish" if recent > midpoint else "bearish" if recent < midpoint else "neutral"


def score_setup(*, cleanliness: float, displacement_atr: float, fvg_depth_atr: float,
                aligned_htf: int = 0, countertrend: bool = False, pd_sweep: bool = False,
                smt: bool = False) -> float:
    """Score evidence (0–4), HTF fit (0–3), and SMT (0–3), clamped to 0–10."""
    evidence = min(1.5, max(0.0, cleanliness)) + min(1.5, max(0.0, (displacement_atr - 1.3) * 0.75 + 0.5)) + min(1.0, max(0.0, fvg_depth_atr))
    htf = min(3, max(-2, aligned_htf)) - (1 if countertrend and not pd_sweep else 0)
    smt_score = 3.0 if smt else 0.0
    return round(max(0.0, min(10.0, evidence + htf + smt_score)), 2)


def smt_divergence(symbol: str, candles: Mapping[str, Sequence[Candle]], pools: Mapping[str, Sequence[LiquidityPool]]) -> bool:
    groups = (("EURUSD", "GBPUSD"), ("NAS100", "SPX500", "US30"))
    group = next((g for g in groups if symbol in g), ())
    # `candles` intentionally maps only the correlated peers; the candidate's
    # own bars are already being evaluated by the caller.
    if len(group) < 2 or not any(peer in candles and candles[peer] for peer in group if peer != symbol):
        return False
    for peer in group:
        if peer == symbol or peer not in candles or not candles[peer]:
            continue
        bars = candles[peer][-4:]
        for pool in pools.get(peer, ()):
            if pool.name == "BSL":
                held = all(b.high <= pool.price for b in bars)
                touched = any(abs(b.high - pool.price) <= max(1e-9, pool.price * 0.0002) for b in bars)
            elif pool.name == "SSL":
                held = all(b.low >= pool.price for b in bars)
                touched = any(abs(b.low - pool.price) <= max(1e-9, pool.price * 0.0002) for b in bars)
            else:
                continue
            if held and touched:
                return True
    return False


def detect_setups(symbol: str, candles: Sequence[Candle], pools: Iterable[LiquidityPool], *, timeframe: str = "M5",
                  htf: Mapping[str, Sequence[Candle]] | None = None, related: Mapping[str, Sequence[Candle]] | None = None,
                  related_pools: Mapping[str, Sequence[LiquidityPool]] | None = None, broker_suffix: str = "") -> list[Setup]:
    """Detect completed sweep/displacement/FVG patterns; output limit midpoint orders."""
    symbol = normalize_symbol(symbol, broker_suffix)
    if timeframe not in ("M5", "M15"):
        raise ValueError("entries are supported only on M5 and M15")
    bars, pools = list(candles), list(pools)
    if len(bars) < 18:
        return []
    avgs = atr(bars)
    trends = [_trend_direction(htf[t]) for t in ("D1", "H4", "W1") if htf and t in htf]
    setups = []
    for si, sweep in enumerate(bars):
        for pool in pools:
            side = "long" if pool.kind == "low" else "short" if pool.kind == "high" else None
            if side is None:
                continue
            swept = sweep.low < pool.price and sweep.close > pool.price if side == "long" else sweep.high > pool.price and sweep.close < pool.price
            if not swept:
                continue
            # Reclaim must complete on sweep bar or within the next three bars.
            reclaim = next((j for j in range(si, min(len(bars), si + 4))
                            if (bars[j].close > pool.price if side == "long" else bars[j].close < pool.price)), None)
            if reclaim is None:
                continue
            extreme = min(b.low for b in bars[si:reclaim+1]) if side == "long" else max(b.high for b in bars[si:reclaim+1])
            for i in range(reclaim + 1, min(len(bars), reclaim + 4)):
                if i < 2:
                    continue
                displacement = bars[i - 1]
                a = avgs[i - 1]
                body = abs(displacement.close - displacement.open)
                impulsive = body >= 1.3 * a and (displacement.close > displacement.open if side == "long" else displacement.close < displacement.open)
                gap_valid = bars[i].low > bars[i - 2].high if side == "long" else bars[i].high < bars[i - 2].low
                if not (impulsive and gap_valid):
                    continue
                lo, hi = (bars[i - 2].high, bars[i].low) if side == "long" else (bars[i].high, bars[i - 2].low)
                entry = (lo + hi) / 2
                stop = extreme - 0.25 * avgs[reclaim] if side == "long" else extreme + 0.25 * avgs[reclaim]
                risk = abs(entry - stop)
                if risk <= 0:
                    continue
                tp = entry + 2 * risk if side == "long" else entry - 2 * risk
                aligned = sum(1 if x == ("bullish" if side == "long" else "bearish") else 0 for x in trends)
                counter = bool(trends and aligned == 0 and "neutral" not in trends)
                smt = smt_divergence(symbol, related or {}, related_pools or {})
                depth = (hi - lo) / max(a, 1e-12)
                score = score_setup(cleanliness=1.5 if reclaim == si else 1.0, displacement_atr=body/max(a, 1e-12),
                                    fvg_depth_atr=depth, aligned_htf=aligned, countertrend=counter,
                                    pd_sweep=pool.name in ("PDH", "PDL"), smt=smt)
                setups.append(Setup(symbol, timeframe, side, pool.name, si, i, lo, hi, entry, stop, tp, a, score,
                                    ("liquidity sweep", "impulsive displacement", "three-candle FVG")))
                break
    return setups


def pending_invalidated(setup: Setup, current_price: float, *, session_ended: bool = False) -> bool:
    """Invalidate an unfilled order at 1.5R adverse extension or session close."""
    if session_ended:
        return True
    extension = setup.entry + 1.5 * setup.risk if setup.side == "long" else setup.entry - 1.5 * setup.risk
    return current_price >= extension if setup.side == "long" else current_price <= extension
