"""Load the playbook and refuse unsafe values."""
import tomllib
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent
PLAYBOOK = PACKAGE / "playbook.toml"
STATE = PACKAGE.parent / "hedge_fund_state"

# Ceilings that editing the playbook cannot raise.
CEILINGS = {"risk_per_trade_pct": 1.0, "daily_loss_limit_pct": 5.0, "kill_switch_drawdown_pct": 15.0}


def load(path=PLAYBOOK):
    with open(path, "rb") as handle:
        book = tomllib.load(handle)
    for key, ceiling in CEILINGS.items():
        value = book["risk"][key]
        if not 0 < value <= ceiling:
            raise ValueError(f"risk.{key} must be above 0 and at most {ceiling}")
    return book
