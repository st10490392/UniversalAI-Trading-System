from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from phantom_fund.shield import AccountProfile, Shield


def test_operator_daily_equity_floor_limits_risk_and_stops_at_floor():
    profile = AccountProfile.from_toml(Path(__file__).parents[1] / 'config/accounts.toml', 'headway_contest')
    shield = Shield(profile)
    common: dict[str, Any] = dict(now=datetime(2026, 12, 8, 15, 30, tzinfo=timezone.utc), entry=100., stop=99.,
                  take_profit=102., tick_size=1., tick_value=1., volume_min=0.01, volume_step=0.01,
                  daily_pnl=0., peak_equity=60.31, side='long', symbol='EURUSD', live_enabled=True,
                  pnl_source='mt5_history_deals', pnl_complete=True)
    assert shield.evaluate(**common, equity=41.31).lot_size == pytest.approx(5.0)
    assert shield.evaluate(**common, equity=33.31).lot_size == pytest.approx(3.0)
    assert shield.evaluate(**common, equity=30.31).reason == 'operator_daily_equity_floor'
    assert shield.evaluate(**common, equity=None).reason == 'operator_daily_equity_unavailable'
