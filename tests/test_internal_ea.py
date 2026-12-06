"""Server-to-server EA gateway: provisioning, commands and telemetry.

Authorization is the CodePhantom backend's answer (license-check.v1), supplied by
tests/conftest.py through a fake transport; no test reaches a real backend.
"""
from conftest import answer
import json
import sqlite3
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

import backend_licensing as licensing
import paper_control

SECRET = "ea_gateway_secret_" + "x" * 32
ACCOUNT = "ea_client_1"
LOGIN = "1234567"
SERVER = "Deriv-Demo"
INSTANCE = "0b5e1c2d-3e4f-4a5b-8c9d-0e1f2a3b4c5d"


@pytest.fixture
def gw(monkeypatch, tmp_path):
    path = tmp_path / "paper.db"
    monkeypatch.setenv("APP_ENV", "staging")
    monkeypatch.setenv("EA_GATEWAY_SECRET", SECRET)
    monkeypatch.setenv("PAPER_STATE_DB", str(path))
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("ALLOW_REAL_ACCOUNTS", "false")
    monkeypatch.delenv("PAPER_ACCOUNTS_JSON", raising=False)
    app = FastAPI()
    app.include_router(paper_control.internal_ea_router)
    app.include_router(paper_control.app.router)
    return path, TestClient(app), {"Authorization": "Bearer " + SECRET}


def body(**over):
    payload = dict(account_key=ACCOUNT, account_label="Client demo", mt5_account_id=LOGIN,
                   mt5_server=SERVER, platform="MT5", execution_mode="broker",
                   risk_mode="percent", risk_value=0.5, daily_loss_cap_pct=2.5,
                   max_dd_cap_pct=7.5, starting_balance=100000, backend_instance_id=INSTANCE)
    payload.update(over)
    return payload


def refuse(monkeypatch, reason="LICENCE_REVOKED"):
    """The backend answers 'no' for every instance, replacing the fake transport."""
    def post(url, headers, payload, timeout):
        return 403, {"data": {
            "schema_version": 1, "checked_at": "2000-01-01T00:00:00+00:00",
            "fresh_until": "2000-01-01T00:05:00+00:00", "authorized": False, "reason": reason,
            "instance_id": payload.get("instance_id") or INSTANCE, "account_type": "DEMO",
            "mode": "PAPER", "connectivity": "ONLINE", "licence_status": reason, "expires_at": None,
            "entitlements": [], "ea_entitled": False, "paper_trading_permitted": False,
            "live_trading_permitted": False}}
    monkeypatch.setattr(licensing.client, "_post", post)
    licensing.client.invalidate()


def test_provision_creates_isolated_account(gw):
    path, client, headers = gw
    r = client.post("/internal/ea/provision", json=body(), headers=headers)
    assert r.status_code == 200
    created = r.json()
    assert created["created"] is True and created["account"] == ACCOUNT
    assert created["control_token"].startswith("uai_ct_") and created["feed_token"].startswith("uai_ft_")
    assert created["caps"]["execution_mode"] == "broker"
    assert created["caps"]["ai_gate_enforce"] is False
    assert created["caps"]["daily_loss_cap_pct"] == 2.5 and created["caps"]["max_dd_cap_pct"] == 7.5
    # Tokens are shown exactly once.
    again = client.post("/internal/ea/provision", json=body(), headers=headers).json()
    assert again["created"] is False and "control_token" not in again
    with sqlite3.connect(path) as db:
        state = json.loads(db.execute("SELECT state FROM engines WHERE account=?", (ACCOUNT,)).fetchone()[0])
        row = db.execute("SELECT control_digest,feed_digest FROM ea_gateway WHERE account=?", (ACCOUNT,)).fetchone()
    assert state["config"]["execution_mode"] == "broker" and state["config"]["paper_mode"] is True
    assert state["registration"]["login"] == LOGIN and state["registration"]["enabled"] is False
    # The backend instance id is the identity authorization is bound to.
    import engine_registry
    assert engine_registry.config(ACCOUNT)["backend_instance_id"] == INSTANCE
    assert row[0] != row[1]



def test_provision_requires_the_gateway_secret(gw):
    path, client, headers = gw
    assert client.post("/internal/ea/provision", json=body()).status_code == 401
    assert client.post("/internal/ea/provision", json=body(),
                       headers={"Authorization": "Bearer nope"}).status_code == 401


def test_provision_refuses_a_live_server_without_the_flag(gw):
    path, client, headers = gw
    assert client.post("/internal/ea/provision", json=body(mt5_server="Deriv-Live"),
                       headers=headers).status_code == 403


def test_commands_follow_backend_authorization_not_local_state(gw, monkeypatch):
    """A refused authorization blocks new exposure while risk-reducing control survives."""
    path, client, headers = gw
    client.post("/internal/ea/provision", json=body(), headers=headers)
    assert client.post(f"/internal/ea/accounts/{ACCOUNT}/commands/RESUME_TRADING", headers=headers).status_code == 200
    refuse(monkeypatch)
    assert client.post(f"/internal/ea/accounts/{ACCOUNT}/commands/RESUME_TRADING", headers=headers).status_code == 403
    assert client.post(f"/internal/ea/accounts/{ACCOUNT}/commands/PAUSE_TRADING", headers=headers).status_code == 200
    assert client.post(f"/internal/ea/accounts/{ACCOUNT}/commands/EMERGENCY_STOP", headers=headers).status_code == 200


def test_an_account_without_a_backend_instance_is_never_authorized(gw):
    """No local fallback: an unbound instance is refused and never defaults to allowed."""
    path, client, headers = gw
    assert client.post("/internal/ea/provision", json=body(account_key="ea_unbound", backend_instance_id=None),
                       headers=headers).status_code == 200
    assert client.post("/internal/ea/accounts/ea_unbound/commands/RESUME_TRADING", headers=headers).status_code == 403
    assert client.get("/internal/ea/accounts/ea_unbound/telemetry", headers=headers).status_code == 200
    assert client.post("/internal/ea/accounts/ea_unbound/commands/EMERGENCY_STOP", headers=headers).status_code == 200



def test_missing_secret_fails_closed(gw, monkeypatch):
    path, client, headers = gw
    monkeypatch.setenv("EA_GATEWAY_SECRET", "")
    assert client.post("/internal/ea/provision", json=body(), headers=headers).status_code == 503
    assert client.get(f"/internal/ea/accounts/{ACCOUNT}/telemetry", headers=headers).status_code == 503


def test_resume_never_clears_a_risk_cap_lock(gw):
    path, client, headers = gw
    client.post("/internal/ea/provision", json=body(), headers=headers)
    with sqlite3.connect(path) as db:
        state = json.loads(db.execute("SELECT state FROM engines WHERE account=?", (ACCOUNT,)).fetchone()[0])
        state["locked"] = "MAX_DRAWDOWN"
        db.execute("UPDATE engines SET state=? WHERE account=?", (json.dumps(state), ACCOUNT))
        db.commit()
    assert client.post(f"/internal/ea/accounts/{ACCOUNT}/commands/RESUME_TRADING", headers=headers).status_code == 409
    assert client.post(f"/internal/ea/accounts/{ACCOUNT}/commands/EMERGENCY_STOP", headers=headers).status_code == 200
    assert client.post(f"/internal/ea/accounts/{ACCOUNT}/commands/RESUME_TRADING", headers=headers).status_code == 409


def test_telemetry_reports_broker_metrics(gw):
    path, client, headers = gw
    created = client.post("/internal/ea/provision", json=body(), headers=headers).json()
    feed = {"Authorization": "Bearer " + created["feed_token"]}
    client.post(f"/accounts/{ACCOUNT}/quotes", headers=feed,
                json=dict(symbol="Germany 40", timestamp=time.time(), bid=25000.0, ask=25010.0,
                          cash_per_price_unit=1.0, volume_min=0.01, volume_step=0.01, volume_max=10.0))
    control = {"Authorization": "Bearer " + created["control_token"]}
    assert client.get(f"/accounts/{ACCOUNT}/status", headers=control).status_code == 200
    r = client.get(f"/internal/ea/accounts/{ACCOUNT}/telemetry", headers=headers)
    assert r.status_code == 200
    dto = r.json()
    assert dto["balance"] == 100000 and dto["equity"] == 100000 and dto["floating_pnl"] == 0
    assert dto["execution_mode"] == "broker" and dto["positions_count"] == 0 and dto["closed_trades_count"] == 0
    assert dto["login"] == LOGIN and dto["server"] == SERVER and dto["broker_execution_requested"] is False
    assert dto["quote_age_seconds"] is not None and dto["caps"]["risk_pct"] == 0.5
    assert dto["last_heartbeat_at"] is not None and dto["heartbeat_age_seconds"] is not None
    assert client.get(f"/internal/ea/accounts/{ACCOUNT}/telemetry",
                      headers=headers).headers["cache-control"] == "no-store"


def test_ai_gate_is_configurable(gw, monkeypatch):
    path, client, headers = gw
    created = client.post("/internal/ea/provision", json=body(account_key="ea_gated"), headers=headers).json()
    assert created["caps"]["ai_gate_enforce"] is False
    monkeypatch.setenv("EA_AI_GATE", "true")
    assert client.post("/internal/ea/provision", json=body(account_key="ea_gated2"),
                       headers=headers).json()["caps"]["ai_gate_enforce"] is True


def test_execution_plan_requires_backend_authorization_and_demo_server(gw, monkeypatch):
    path, client, headers = gw
    client.post("/internal/ea/provision", json=body(), headers=headers)
    refuse(monkeypatch)
    plan = client.get(f"/internal/ea/accounts/{ACCOUNT}/execution-plan",
                      params={"mt5_account_id": LOGIN, "mt5_server": SERVER}, headers=headers)
    assert plan.status_code == 403
    monkeypatch.setattr(licensing.client, "_post",
                        lambda url, headers_, payload, timeout: (200, answer(instance_id=INSTANCE)))
    licensing.client.invalidate()
    plan = client.get(f"/internal/ea/accounts/{ACCOUNT}/execution-plan",
                      params={"mt5_account_id": LOGIN, "mt5_server": SERVER}, headers=headers)
    assert plan.status_code == 200 and plan.json()["enabled"] is False and plan.json()["positions"] == []
    assert client.get(f"/internal/ea/accounts/{ACCOUNT}/execution-plan",
                      params={"mt5_account_id": LOGIN, "mt5_server": "Deriv-Live"}, headers=headers).status_code == 403
    assert client.get(f"/internal/ea/accounts/{ACCOUNT}/execution-plan",
                      params={"mt5_account_id": "999", "mt5_server": SERVER}, headers=headers).status_code == 403


def test_execution_plan_executes_only_after_activation(gw):
    path, client, headers = gw
    client.post("/internal/ea/provision", json=body(), headers=headers)
    with sqlite3.connect(path) as db:
        state = json.loads(db.execute("SELECT state FROM engines WHERE account=?", (ACCOUNT,)).fetchone()[0])
        state["registration"]["enabled"] = True
        db.execute("UPDATE engines SET state=? WHERE account=?", (json.dumps(state), ACCOUNT))
        db.commit()
    plan = client.get(f"/internal/ea/accounts/{ACCOUNT}/execution-plan",
                      params={"mt5_account_id": LOGIN, "mt5_server": SERVER}, headers=headers).json()
    assert plan["enabled"] is True and plan["risk"]["max_dd_cap_pct"] == 7.5 and plan["symbols"]
    assert client.post(f"/internal/ea/accounts/{ACCOUNT}/commands/PAUSE_TRADING", headers=headers).status_code == 200
    assert client.get(f"/internal/ea/accounts/{ACCOUNT}/execution-plan",
                      params={"mt5_account_id": LOGIN, "mt5_server": SERVER}, headers=headers).json()["enabled"] is False


def test_master_feed_broadcasts_every_account(gw):
    path, client, headers = gw
    first = client.post("/internal/ea/provision", json=body(account_key="ea_one"), headers=headers).json()
    second = client.post("/internal/ea/provision", json=body(account_key="ea_two",
                                                             mt5_server="FTMO-Demo"), headers=headers).json()
    assert client.get("/internal/ea/feed-symbols", headers=headers).json()["symbols"] == ["Germany 40", "US Tech 100"]
    stamp = time.time()
    r = client.post("/internal/ea/feed/quote", headers=headers,
                    json=dict(symbol="Germany 40", timestamp=stamp, bid=25000.0, ask=25010.0,
                              cash_per_price_unit=1.0, volume_min=0.01, volume_step=0.01, volume_max=10.0))
    assert r.status_code == 200
    assert {row["account"] for row in r.json()["applied"]} == {"ea_one", "ea_two"}
    assert all(row["last_heartbeat_at"] == stamp for row in r.json()["applied"])
    assert client.get("/internal/ea/accounts", headers=headers).json()["accounts"][0]["last_heartbeat_at"] == stamp
    gold = client.post("/internal/ea/feed/quote", headers=headers,
                       json=dict(symbol="Wall Street 30", timestamp=time.time(), bid=2600.0, ask=2601.0,
                                 cash_per_price_unit=1.0, volume_min=0.01, volume_step=0.01, volume_max=10.0))
    assert gold.json()["applied"] == [] and len(gold.json()["skipped"]) == 2
    assert gold.json()["skipped"][0]["reason"] == "Untracked symbol"
    assert {row["account"] for row in gold.json()["skipped"]} == {"ea_one", "ea_two"}
    assert first["feed_token"] != second["feed_token"]
    # Shadowed Gold setups still get marked equity, so the account can recover.
    shadowed = client.post("/internal/ea/feed/quote", headers=headers,
                           json=dict(symbol="XAUUSD", timestamp=time.time(), bid=2600.0, ask=2601.0,
                                     cash_per_price_unit=1.0, volume_min=0.01, volume_step=0.01, volume_max=10.0))
    assert {row["account"] for row in shadowed.json()["applied"]} == {"ea_one", "ea_two"}



def test_feed_skips_an_account_without_capital(gw, monkeypatch):
    """A signal-only registry row must not fail the feed for accounts that trade."""
    path, client, headers = gw
    monkeypatch.setenv("PAPER_ACCOUNTS_JSON", json.dumps({
        "alerts_only": {"profile": "prop_firm_matchtrader",
                        "config": "config/family_demo_mt5.json",
                        "control_token_env": "ALERTS_CONTROL", "feed_token_env": "ALERTS_FEED"}}))
    monkeypatch.setenv("ALERTS_CONTROL", "alerts-control-token-" + "a" * 24)
    monkeypatch.setenv("ALERTS_FEED", "alerts-feed-token-" + "b" * 24)
    client.post("/internal/ea/provision", json=body(), headers=headers)
    r = client.post("/internal/ea/feed/quote", headers=headers,
                    json=dict(symbol="Germany 40", timestamp=time.time(), bid=25000.0, ask=25010.0,
                              cash_per_price_unit=1.0, volume_min=0.01, volume_step=0.01, volume_max=10.0))
    assert r.status_code == 200
    assert {row["account"] for row in r.json()["applied"]} == {ACCOUNT}
    skipped = r.json()["skipped"]
    assert [row["account"] for row in skipped] == ["alerts_only"]
    assert skipped[0]["status"] == 409 and "capital" in skipped[0]["reason"]

