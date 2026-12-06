"""Backend instance binding: engine registry first, EA_INSTANCE_IDS_JSON as fallback.

Authorization itself is the backend's answer (license-check.v1), faked by
tests/conftest.py; nothing here reaches a real backend or a broker.
"""
import json

from fastapi import FastAPI
from fastapi.testclient import TestClient

import pytest

import backend_licensing as licensing
import brain
import engine_registry
import paper_control

SECRET = "ea_gateway_secret_" + "x" * 32
LOGIN = "1234567"
SERVER = "Deriv-Demo"
INSTANCE = "0b5e1c2d-3e4f-4a5b-8c9d-0e1f2a3b4c5d"
OTHER = "1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_ENV", "staging")
    monkeypatch.setenv("EA_GATEWAY_SECRET", SECRET)
    monkeypatch.setenv("PAPER_STATE_DB", str(tmp_path / "paper.db"))
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("ALLOW_REAL_ACCOUNTS", "false")
    monkeypatch.delenv("PAPER_ACCOUNTS_JSON", raising=False)
    monkeypatch.delenv("EA_INSTANCE_IDS_JSON", raising=False)
    app = FastAPI()
    app.include_router(paper_control.internal_ea_router)
    return TestClient(app), {"Authorization": "Bearer " + SECRET}


def provision(client, headers, account_key, instance_id=INSTANCE, login=LOGIN):
    body = dict(account_key=account_key, account_label="Client demo", mt5_account_id=login,
                mt5_server=SERVER, platform="MT5", execution_mode="broker", risk_mode="percent",
                risk_value=0.5, daily_loss_cap_pct=2.5, max_dd_cap_pct=7.5, starting_balance=100000)
    if instance_id is not None:
        body["backend_instance_id"] = instance_id
    return client.post("/internal/ea/provision", json=body, headers=headers)


def test_registry_binding_is_authoritative(engine, monkeypatch):
    client, headers = engine
    assert provision(client, headers, "ea_one").status_code == 200
    assert brain._instance_id(LOGIN) == INSTANCE
    # A registry row is never overridden by the interim env mapping.
    monkeypatch.setenv("EA_INSTANCE_IDS_JSON", json.dumps({LOGIN: OTHER}))
    assert brain._instance_id(LOGIN) == INSTANCE


def test_registry_row_without_a_binding_cannot_be_overridden(engine, monkeypatch):
    client, headers = engine
    assert provision(client, headers, "ea_one", instance_id=None).status_code == 200
    monkeypatch.setenv("EA_INSTANCE_IDS_JSON", json.dumps({LOGIN: INSTANCE}))
    assert brain._instance_id(LOGIN) is None
    assert brain._ea_authorized(LOGIN) is False


def test_env_mapping_only_binds_logins_the_registry_does_not_know(engine, monkeypatch):
    monkeypatch.setenv("EA_INSTANCE_IDS_JSON", json.dumps({LOGIN: INSTANCE}))
    assert brain._instance_id(LOGIN) == INSTANCE
    assert brain._ea_authorized(LOGIN) is True


def test_ambiguous_or_malformed_bindings_fail_closed(engine, monkeypatch):
    client, headers = engine
    assert provision(client, headers, "ea_one", instance_id=INSTANCE).status_code == 200
    assert provision(client, headers, "ea_two", instance_id=OTHER).status_code == 200
    assert brain._instance_id(LOGIN) is None  # two rows, two ids: never a guess
    monkeypatch.setenv("EA_INSTANCE_IDS_JSON", json.dumps({LOGIN: "not-a-uuid"}))
    assert brain._instance_id(LOGIN) is None


def test_no_binding_never_calls_the_backend(engine, monkeypatch):
    monkeypatch.delenv("EA_INSTANCE_IDS_JSON", raising=False)
    calls = []
    monkeypatch.setattr(licensing.client, "_post", lambda *a, **k: calls.append(a) or (200, {}))
    assert brain._instance_id(LOGIN) is None
    assert brain._ea_authorized(LOGIN) is False
    assert calls == []  # unauthorized without any network attempt


def test_registry_failure_is_refused_not_fallback(engine, monkeypatch):
    client, headers = engine
    assert provision(client, headers, "ea_one").status_code == 200
    monkeypatch.setattr(engine_registry, "provisioned", lambda: (_ for _ in ()).throw(RuntimeError("store down")))
    monkeypatch.setenv("EA_INSTANCE_IDS_JSON", json.dumps({LOGIN: INSTANCE}))
    assert brain._instance_id(LOGIN) is None  # an unreadable registry never authorizes
