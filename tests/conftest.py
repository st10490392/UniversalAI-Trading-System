"""Shared test wiring: the CodePhantom backend is the licensing authority.

Every test gets a configured backend client whose transport is a fake, so no
test can reach a real deployment or rely on a local licence row. Tests that want
a refusal replace the transport themselves.
"""
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

# The modules under test live at the repository root. Inserting it makes the
# suite importable from any working directory and on interpreters that do not
# put the current directory on sys.path (embedded builds).
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import backend_licensing as licensing

INSTANCE_ID = "0b5e1c2d-3e4f-4a5b-8c9d-0e1f2a3b4c5d"
TEST_KEY = "cpk_test_only_a_fake_credential"

SECRET_KEYS = {"CODEPHANTOM_BACKEND_URL": "https://backend.test.internal", "CP_ENGINE_KEY": TEST_KEY}


def answer(*, authorized=True, reason="AUTHORIZED", instance_id=INSTANCE_ID,
           account_type="DEMO", paper=True, window_seconds=300):
    checked = datetime.now(timezone.utc)
    fresh = checked + timedelta(seconds=window_seconds)
    return {"data": {
        "schema_version": 1, "checked_at": checked.isoformat(), "fresh_until": fresh.isoformat(),
        "authorized": authorized, "reason": reason, "instance_id": instance_id,
        "account_type": account_type, "mode": "PAPER", "connectivity": "ONLINE",
        "licence_status": "ACTIVE" if authorized else reason, "expires_at": None,
        "entitlements": ["ea.monitoring"] if authorized else [], "ea_entitled": authorized,
        "paper_trading_permitted": paper and authorized, "live_trading_permitted": False,
    }}


@pytest.fixture(autouse=True)
def backend_license(monkeypatch):
    """Authorized demo account by default; a fake transport, never a real call."""
    for key, value in SECRET_KEYS.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("LICENSE_CHECK_FRESHNESS_SECONDS", "300")
    licensing.client.invalidate()
    monkeypatch.setattr(licensing.client, "_credential_retired", False)
    monkeypatch.setattr(licensing.client, "_post", lambda url, headers, body, timeout: (200, answer()))
    yield
    licensing.client.invalidate()
