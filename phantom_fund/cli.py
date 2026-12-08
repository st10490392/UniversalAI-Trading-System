"""Operator CLI for deterministic Phantom Fund readiness checks."""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from .quant.model import SetupEdgeModel
from .shield import AccountProfile
from .strategy.lsdf_engine import Candle, LiquidityPool, SYMBOLS, detect_setups

BASES = {"EURUSD": 1.08, "GBPUSD": 1.27, "XAUUSD": 2650.0, "NAS100": 20000.0, "US30": 44000.0, "SPX500": 6000.0}
LEADERS = {"EURUSD", "NAS100"}


def _trend(base: float, end: datetime, bars: int = 40) -> list[Candle]:
    out = []
    for i in range(bars):
        mid = base * (0.975 + i * 0.0007)
        out.append(Candle(end - timedelta(days=bars-i), mid, mid + base*.0004,
                          mid - base*.0004, mid + base*.00015))
    return out


def _synthetic_market(symbol: str, now: datetime, offset: int) -> tuple[list[Candle], list[LiquidityPool]]:
    """Create deterministic OHLC bars with a clean sweep, impulse, and FVG."""
    base = BASES[symbol]; unit = base * 0.0002
    t0 = now - timedelta(minutes=5*(14+offset))
    bars = [Candle(t0+timedelta(minutes=5*i), base, base+unit, base-unit, base) for i in range(14+offset)]
    if symbol in LEADERS:
        bars.extend([
            Candle(now, base-unit, base+unit, base-4*unit, base-unit/2),
            Candle(now+timedelta(minutes=5), base-unit/2, base+6*unit, base-unit/2, base+5*unit),
            Candle(now+timedelta(minutes=10), base+3.5*unit, base+4*unit, base+3*unit, base+3.5*unit),
            Candle(now+timedelta(minutes=15), base+3.5*unit, base+4*unit, base+3.2*unit, base+3.6*unit),
        ])
    else:
        # Correlated peers retest equal lows but hold them while the leader sweeps.
        level = base-unit
        for i in range(4):
            bars.append(Candle(now+timedelta(minutes=5*i), base, base+unit, level, base+unit/2))
    pools = [LiquidityPool("PDL", base-2*unit, "low")]
    if symbol not in LEADERS:
        pools.append(LiquidityPool("SSL", base-unit, "low"))
    return bars, pools


def _market_records(now: datetime, offset: int) -> list[dict]:
    markets = {s: _synthetic_market(s, now, offset) for s in SYMBOLS}
    related_group = {"EURUSD": ("GBPUSD",), "GBPUSD": ("EURUSD",),
                     "NAS100": ("SPX500", "US30"), "SPX500": ("NAS100", "US30"),
                     "US30": ("NAS100", "SPX500"), "XAUUSD": ()}
    result = []
    for symbol, (bars, pools) in markets.items():
        related = {name: markets[name][0] for name in related_group[symbol]}
        related_pools = {name: markets[name][1] for name in related}
        daily = _trend(BASES[symbol], now)
        htf = {"D1": daily, "H4": daily, "W1": daily}
        setups = detect_setups(symbol, bars, pools, timeframe="M5", htf=htf,
                               related=related, related_pools=related_pools)
        for setup in setups:
            unit = BASES[symbol]*.0002
            result.append({"setup": setup, "broker_symbol": symbol,
                           "contract": {"tick_size": BASES[symbol]*.00001, "tick_value": 1.0,
                                        "contract_size": 100000.0, "volume_min": .01,
                                        "volume_step": .01, "spread": unit*.05},
                           "current_price": bars[-1].close,
                           "features": {"score": setup.score, "atr": setup.atr,
                                        "fvg_width": setup.fvg_high-setup.fvg_low,
                                        "displacement": setup.atr*2.3, "side_long": 1.0}})
    return result


def _train_smoke_model() -> SetupEdgeModel:
    rows = []
    for i in range(120):
        base = BASES[SYMBOLS[i % len(SYMBOLS)]]
        scale = 0.8 + (i % 9) * .05
        won = i % 5 != 0
        rows.append({"score": 9.2+(i%5)*.1, "atr": base*.0005*scale,
                     "fvg_width": base*.0004*scale, "displacement": base*.00115*scale,
                     "side_long": float(i%2), "win": won,
                     "realized_r": .7 if won else -.1})
    return SetupEdgeModel().fit(rows)


def shadow_dry_run(state_dir: str | Path | None = None) -> dict:
    """Exercise both SAST session cycles using synthetic six-market data."""
    from . import mcp_server
    from .mcp_server import FundService

    model = _train_smoke_model()
    previous_predictor = mcp_server.predict_setup_edge
    mcp_server.predict_setup_edge = model.predict_setup_edge
    if state_dir is None:
        run_id = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        state_dir = Path("fund_state") / "shadow-dry-run" / run_id
    output = Path(state_dir); output.mkdir(parents=True, exist_ok=True)
    sast = ZoneInfo("Africa/Johannesburg")
    cycles = (("london", datetime(2026, 12, 7, 10, 0, tzinfo=sast), 0),
              ("nyse", datetime(2026, 12, 7, 17, 0, tzinfo=sast), 5))
    report = {"mode": "shadow", "live_trading_enabled": False, "symbols": list(SYMBOLS), "cycles": []}
    state = {"now": cycles[0][1].astimezone(timezone.utc), "records": []}
    service = FundService(data_provider=lambda: state["records"], state_dir=output,
        profile=AccountProfile(), live_enabled=False, calendar_path="config/calendar.toml",
        clock=lambda: state["now"])
    try:
        for name, local_now, offset in cycles:
            now = local_now.astimezone(timezone.utc)
            state["now"] = now
            state["records"] = _market_records(now, offset)
            signals = service.scan_active_windows(now)
            executed = None
            if signals:
                executed = service.execute_approved_signal(signals[0]["signal_id"],
                    f"Automated {name} shadow readiness cycle; synthetic data only.")
            # Treat the paper fill as closed between the London and NY rehearsal.
            service.open_positions = 0
            service.log_session_review(f"{name.title()} shadow cycle: {len(signals)} eligible directive(s); "
                                       f"{'one shadow fill recorded' if executed else 'no shadow fill'}; synthetic bars.")
            report["cycles"].append({"window": name, "symbols_processed": len(SYMBOLS), "setup_candidates": len(state["records"]),
                "qualified_signals": len(signals), "shadow_fill": bool(executed),
                "executed_signal_id": executed["signal_id"] if executed else None,
                "trades_csv": str(output/"trades.csv"), "learning_md": str(output/"learning.md")})
    finally:
        mcp_server.predict_setup_edge = previous_predictor
    report["ready"] = len(report["cycles"]) == 2 and all(x["shadow_fill"] for x in report["cycles"])
    report["trades_csv"] = str(output/"trades.csv")
    report["learning_md"] = str(output/"learning.md")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m phantom_fund.cli")
    sub = parser.add_subparsers(dest="command", required=True)
    dry = sub.add_parser("shadow-dry-run", help="simulate the London and NYSE cycles in shadow mode")
    dry.add_argument("--state-dir", default=None)
    args = parser.parse_args(argv)
    if args.command == "shadow-dry-run":
        report = shadow_dry_run(args.state_dir)
        print("PHANTOM FUND SHADOW READINESS")
        print(f"Live trading: {'ENABLED' if report['live_trading_enabled'] else 'DISABLED'}")
        print(f"Symbols: {', '.join(report['symbols'])}")
        for cycle in report["cycles"]:
            print(f"{cycle['window'].upper()}: symbols={cycle['symbols_processed']} setups={cycle['setup_candidates']} eligible={cycle['qualified_signals']} shadow_fill={cycle['shadow_fill']}")
        print(f"Trades: {report['trades_csv']}")
        print(f"Reviews: {report['learning_md']}")
        print(f"Ready: {'YES' if report['ready'] else 'NO'}")
        return 0 if report["ready"] else 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
