"""Command line. Run from the repository root: python -m hedge_fund <command>"""
import argparse
import json
import math
from datetime import datetime, timedelta, timezone

from dotenv import load_dotenv

from research_lab import ROOT

from . import agent, broker, config, data as market_data, journal, lab, shield, strategies


def read_research(state):
    path = state / "research.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def rule_proposal(data, book, research, name):
    params = (research.get(name) or {}).get("latest_params")
    if not params:
        return None
    side, stop = strategies.signals(name, data, params)
    if not (side[-1] and strategies.entry_mask(name, data)[-1]):
        return None
    return make_proposal(data, book, name, "BUY" if side[-1] > 0 else "SELL", float(stop[-1]),
                         None, params["rr"], strategies.STRATEGIES[name]["reason"], "rule")


def make_proposal(data, book, name, side, stop, target, rr, reason, source):
    last = data.iloc[-1]
    # Paper entry estimate: last close, plus the spread for a buy.
    entry = float(last.close + (last.spread_points * last.point_size if side == "BUY" else 0))
    if target is None:
        target = entry + rr * (entry - stop)
    close = (last.time + timedelta(minutes=15)).to_pydatetime()
    return shield.Proposal(f"{source}-{name}-{int(close.timestamp())}", name, book["mandate"]["symbol"], side,
                           entry, stop, float(target), close, reason, source)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m hedge_fund", description="PAPER-ONLY mini hedge fund")
    parser.add_argument("command", choices=["research", "scan", "ask", "approve", "settle", "brief"])
    parser.add_argument("proposal_id", nargs="?", help="for approve")
    parser.add_argument("--csv", action="append", help="M15 CSV file(s) with UTC times")
    args = parser.parse_args(argv)
    load_dotenv(ROOT / ".env", override=False)
    book, state = config.load(), config.STATE
    state.mkdir(exist_ok=True)
    account = broker.load_account(book, state)
    research = read_research(state)
    now = datetime.now(timezone.utc)
    print(f"MODE: {broker.MODE}")

    if args.command == "brief":
        print(f"Balance {account.balance:.2f}  peak {account.peak:.2f}  kill switch {'ON' if account.killed else 'off'}")
        print(f"Open: {[p['id'] for p in account.open]}  Waiting for your approval: {list(account.pending)}")
        passed = [n for n, v in research.items() if v["passed"]]
        print(f"Rules that passed all 7 gates: {passed or 'none, so the answer is: no trade'}")
        print("Last decisions:", *journal.recent(state, count=5), sep="\n  ")
        return

    data = market_data.load(args.csv or market_data.default_paths(book["mandate"]["symbol"]))
    print(f"Data ends {data.time.iloc[-1]} (UTC bar open)")

    if args.command == "research":
        results = lab.research(data, book)
        for res in results:
            print(f"\n{res['strategy']}: {'PASSED' if res['passed'] else 'FAILED'}")
            for gate, (ok, detail) in res["gates"].items():
                print(f"  {'pass' if ok else 'FAIL'}  {gate:<16} {detail}")
        saved = {r["strategy"]: {**r, "gates": {k: [bool(ok), d] for k, (ok, d) in r["gates"].items()},
                                 "passed": bool(r["passed"]), "data_end": str(data.time.iloc[-1])}
                 for r in results}
        (state / "research.json").write_text(json.dumps(saved, indent=1), encoding="utf-8")
    elif args.command == "scan":
        found = [p for p in (rule_proposal(data, book, research, n) for n in strategies.STRATEGIES) if p]
        if not found:
            print("No rule signal on the latest bar (run 'research' first if you have not).")
        for p in found:
            why, lots = broker.submit(book, state, account, p, now, gates_passed=research[p.strategy]["passed"])
            print(p.id, p.side, f"stop {p.stop:.2f} target {p.target:.2f}",
                  "BLOCKED: " + "; ".join(why) if why else f"WAITING for approval, {lots} lots")
    elif args.command == "ask":
        decision = agent.run(agent.Desk(data, book, account, research, state))
        journal.log(state, "ai_decision", data_end=str(data.time.iloc[-1]), **decision)
        print(json.dumps(decision, indent=1))
        if decision["action"] == "propose" and all(map(math.isfinite, (decision["stop"], decision["target"]))):
            p = make_proposal(data, book, "ai_discretionary", decision["side"], decision["stop"],
                              decision["target"], None, decision["reason"], "ai")
            # The AI's own judgment has no backtest, so it has not passed the gates.
            why, lots = broker.submit(book, state, account, p, now, gates_passed=False)
            print("Shield:", "BLOCKED: " + "; ".join(why) if why else f"WAITING for approval, {lots} lots")
    elif args.command == "approve":
        pending = account.pending.get(args.proposal_id)
        passed = bool(pending and research.get(pending["strategy"], {}).get("passed"))
        why = broker.approve(book, state, account, args.proposal_id, now, gates_passed=passed)
        print("Not opened: " + "; ".join(why) if why else "Opened on PAPER.")
    elif args.command == "settle":
        for position in list(account.open):
            opened = datetime.fromisoformat(position["opened"])
            for row in data[data.time >= opened].itertuples():
                broker.settle(book, state, account, {
                    "time": row.time.to_pydatetime(), "open": row.open, "high": row.high, "low": row.low,
                    "close": row.close, "spread": row.spread_points * row.point_size})
        print(f"Balance {account.balance:.2f}, still open: {len(account.open)}")


if __name__ == "__main__":
    main()
