"""Existing-account instance rebinding: binding only, never identity or risk.

The backend decides which ea_instances row belongs to which customer/account;
this suite proves the engine persists exactly that binding, keeps everything
else intact, and fails closed when the binding cannot be established. No real
backend, broker or licence row is involved: authorization answers come from a
fake transport (see tests/conftest.py).
"""
from conftest import answer
import json
import sqlite3
from contextlib import contextmanager

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import backend_licensing as licensing
import engine_registry
import internal_ea
import paper_control
from control_storage import transaction

SECRET = "ea_gateway_secret_" + "x" * 32
ACCOUNT = "ea_client_1"
OTHER_ACCOUNT = "ea_client_2"
LOGIN = "1234567"
OTHER_LOGIN = "7654321"
SERVER = "Deriv-Demo"
OLD = "0b5e1c2d-3e4f-4a5b-8c9d-0e1f2a3b4c5d"
NEW = "1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"


@pytest.fixture
def gw(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_ENV", "staging")
    monkeypatch.setenv("EA_GATEWAY_SECRET", SECRET)
    monkeypatch.setenv("PAPER_STATE_DB", str(tmp_path / "paper.db"))
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("ALLOW_REAL_ACCOUNTS", "false")
    monkeypatch.delenv("PAPER_ACCOUNTS_JSON", raising=False)
    monkeypatch.delenv("EA_INSTANCE_IDS_JSON", raising=False)
    app = FastAPI()
    app.include_router(paper_control.internal_ea_router)
    app.include_router(paper_control.app.router)
    return TestClient(app), {"Authorization": "Bearer " + SECRET}, tmp_path / "paper.db"


def body(account=ACCOUNT, login=LOGIN, instance=OLD, **over):
    payload = dict(account_key=account, account_label="Client demo", mt5_account_id=login,
                   mt5_server=SERVER, platform="MT5", execution_mode="broker", risk_mode="percent",
                   risk_value=0.5, daily_loss_cap_pct=2.5, max_dd_cap_pct=7.5, starting_balance=100000)
    if instance is not None:
        payload["backend_instance_id"] = instance
    payload.update(over)
    return payload


def provision(client, headers, **over):
    return client.post("/internal/ea/provision", json=body(**over), headers=headers)


def plan(client, headers, account=ACCOUNT, login=LOGIN):
    return client.get(f"/internal/ea/accounts/{account}/execution-plan",
                      params={"mt5_account_id": login, "mt5_server": SERVER}, headers=headers)


def answers_for(monkeypatch, authorized_ids):
    """Backend answers: authorized only for the listed instance ids."""
    def post(url, headers, payload, timeout):
        instance = payload.get("instance_id") or ""
        ok = instance in authorized_ids
        return (200 if ok else 403), answer(authorized=ok, instance_id=instance,
                                           reason="AUTHORIZED" if ok else "EA_INSTANCE_NOT_ACTIVE")
    monkeypatch.setattr(licensing.client, "_post", post)
    licensing.client.invalidate()


def gateway_rows(path):
    connection = sqlite3.connect(path)
    try:
        return connection.execute(
            "SELECT account,config,login,server,control_digest,feed_digest FROM ea_gateway").fetchall()
    finally:
        connection.close()


def engine_state(account):
    with transaction(lock="engine:" + account) as db:
        return db.execute("SELECT state FROM engines WHERE account=?", (account,)).fetchone()["state"]


def test_existing_account_receives_a_new_binding(gw):
    client, headers, _ = gw
    assert provision(client, headers).status_code == 200
    again = provision(client, headers, instance=NEW)
    assert again.status_code == 200 and again.json()["created"] is False


def test_rebinding_leaves_credentials_identity_and_risk_state_untouched(gw):
    client, headers, db_path = gw
    created = provision(client, headers).json()
    before = gateway_rows(db_path)[0]
    state_before = engine_state(ACCOUNT)

    assert provision(client, headers, instance=NEW).status_code == 200
    after = gateway_rows(db_path)[0]
    assert after[2:] == before[2:]  # login, server, control digest, feed digest unchanged
    assert after[2] == LOGIN and after[3] == SERVER
    assert json.loads(after[1])["backend_instance_id"] == NEW
    assert json.loads(after[1])["config"] == json.loads(before[1])["config"]  # profile template untouched
    assert created["control_token"] and created["feed_token"]  # shown once at creation only
    assert json.loads(after[1]).get("control_digest") is None  # digests live in columns, never config
    assert engine_state(ACCOUNT) == state_before  # caps, profile and registration untouched


def test_rebinding_does_not_create_a_duplicate_engine_account(gw):
    client, headers, db_path = gw
    provision(client, headers)
    for instance in (NEW, None, NEW):
        assert provision(client, headers, instance=instance).status_code == 200
    assert len(gateway_rows(db_path)) == 1


def test_missing_binding_preserves_the_stored_one(gw):
    client, headers, _ = gw
    provision(client, headers)
    assert provision(client, headers, instance=None).status_code == 200
    assert engine_registry.config(ACCOUNT)["backend_instance_id"] == OLD


def test_malformed_instance_id_is_refused_before_any_write(gw):
    client, headers, db_path = gw
    provision(client, headers)
    assert provision(client, headers, instance="not-a-uuid").status_code == 422
    assert provision(client, headers, instance=OLD[:8]).status_code == 422
    assert engine_registry.config(ACCOUNT)["backend_instance_id"] == OLD
    assert len(gateway_rows(db_path)) == 1


def test_a_revoked_instance_cannot_authorize_new_entries_and_rebinding_fixes_it(gw, monkeypatch):
    client, headers, _ = gw
    provision(client, headers)
    answers_for(monkeypatch, {NEW})  # only the replacement instance is authorized
    assert plan(client, headers).status_code == 403  # still bound to the revoked instance
    assert provision(client, headers, instance=NEW).status_code == 200
    assert plan(client, headers).status_code == 200


def test_cached_authorization_for_the_old_instance_is_not_reused(gw, monkeypatch):
    client, headers, _ = gw
    provision(client, headers)
    assert plan(client, headers).status_code == 200  # conftest fake authorizes everything
    answers_for(monkeypatch, {NEW})
    assert provision(client, headers, instance=NEW).status_code == 200
    assert plan(client, headers).status_code == 200
    answers_for(monkeypatch, {OLD})  # a stale answer for the old id must not authorize
    licensing.client.invalidate()
    assert plan(client, headers).status_code == 403


def test_an_instance_already_bound_elsewhere_is_refused(gw):
    client, headers, _ = gw
    provision(client, headers, instance=OLD)
    provision(client, headers, account=OTHER_ACCOUNT, login=OTHER_LOGIN, instance=NEW)
    assert provision(client, headers, instance=NEW).status_code == 409
    assert engine_registry.config(ACCOUNT)["backend_instance_id"] == OLD
    assert engine_registry.config(OTHER_ACCOUNT)["backend_instance_id"] == NEW


def test_risk_reducing_commands_stay_available_while_unauthorized(gw, monkeypatch):
    client, headers, _ = gw
    provision(client, headers)
    answers_for(monkeypatch, set())
    assert plan(client, headers).status_code == 403
    assert client.post(f"/internal/ea/accounts/{ACCOUNT}/commands/PAUSE_TRADING", headers=headers).status_code == 200
    assert client.post(f"/internal/ea/accounts/{ACCOUNT}/commands/EMERGENCY_STOP", headers=headers).status_code == 200
    assert client.post(f"/internal/ea/accounts/{ACCOUNT}/commands/RESUME_TRADING", headers=headers).status_code == 403


def test_a_binding_that_cannot_be_persisted_leaves_the_account_fail_closed(gw, monkeypatch):
    client, headers, _ = gw
    provision(client, headers)
    answers_for(monkeypatch, {OLD})
    assert plan(client, headers).status_code == 200  # cached trust exists for the old instance

    real_transaction = internal_ea.transaction

    class ReadOnly:
        def __init__(self, inner):
            self.inner = inner

        def execute(self, sql, params=None):
            if sql.strip().upper().startswith("UPDATE"):
                class Refused:
                    rowcount = 0

                return Refused()
            return self.inner.execute(sql, params or ())

    @contextmanager
    def failing(lock):
        with real_transaction(lock=lock) as db:
            yield ReadOnly(db)

    monkeypatch.setattr(internal_ea, "transaction", failing)
    try:
        assert provision(client, headers, instance=NEW).status_code == 503
    finally:
        monkeypatch.setattr(internal_ea, "transaction", real_transaction)

    assert engine_registry.config(ACCOUNT)["backend_instance_id"] == OLD
    answers_for(monkeypatch, set())  # the backend has since revoked that instance
    assert plan(client, headers).status_code == 403


def test_a_new_account_without_a_binding_stays_monitoring_only(gw, monkeypatch):
    client, headers, _ = gw
    assert provision(client, headers, instance=None).status_code == 200
    answers_for(monkeypatch, {OLD})
    assert plan(client, headers).status_code == 403
    assert client.get(f"/internal/ea/accounts/{ACCOUNT}/telemetry", headers=headers).status_code == 200
    assert engine_registry.config(ACCOUNT)["backend_instance_id"] is None