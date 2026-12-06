import json

import pytest
from fastapi.testclient import TestClient

import backend_licensing
import brain
from conftest import INSTANCE_ID, answer


@pytest.mark.parametrize("matches,paper,granted", [
    (True, True, True), (False, True, False), (True, False, False),
])
def test_bridge_poll_requires_bound_paper_grant(tmp_path, monkeypatch, matches, paper, granted):
    monkeypatch.setattr(brain, "DB_PATH", tmp_path / "accounts.db")
    monkeypatch.setenv("EA_INSTANCE_IDS_JSON", json.dumps({"123": INSTANCE_ID}))
    monkeypatch.setattr(brain, "_registry_binding", lambda login: ("missing", None))
    monkeypatch.setattr(backend_licensing.client, "_post",
                        lambda *args: (200, answer(paper=paper)))
    brain.init_db()
    with brain._connect() as db:
        db.execute("INSERT INTO accounts(account_id,broker_server,account_type,risk_pct,"
                   "max_daily_dd_pct,max_total_dd_pct) VALUES('123','demo','broker',1,4,8)")
    instance = INSTANCE_ID if matches else "11111111-1111-4111-8111-111111111111"
    response = TestClient(brain.app).post("/api/ea/paper-poll", json={
        "account_id": "123", "symbol": "EURUSD", "bridge_instance": instance,
        "balance": 10000, "equity": 9900,
    })
    assert response.status_code == 200
    if granted:
        assert response.json()["paper_instance_id"] == INSTANCE_ID
        assert response.json()["decision"] == "WAIT"
    else:
        assert response.json() == {"command": "UNAUTHORIZED"}


def test_legacy_poll_requires_paper_permission(tmp_path, monkeypatch):
    monkeypatch.setattr(brain, "DB_PATH", tmp_path / "accounts.db")
    monkeypatch.setattr(brain, "_instance_id", lambda account: INSTANCE_ID)
    monkeypatch.setattr(backend_licensing.client, "_post",
                        lambda *args: (200, answer(authorized=True, paper=False)))
    response = TestClient(brain.app).get("/api/ea/poll/123/EURUSD")
    assert response.status_code == 200
    assert response.json() == {"command": "UNAUTHORIZED"}


def test_resume_rechecks_authority_after_a_cached_grant(tmp_path, monkeypatch):
    monkeypatch.setattr(brain, "DB_PATH", tmp_path / "accounts.db")
    monkeypatch.setattr(brain, "_instance_id", lambda account: INSTANCE_ID)
    assert brain._ea_authorized("123", expected_instance=INSTANCE_ID)
    monkeypatch.setattr(backend_licensing.client, "_post",
                        lambda *args: (403, answer(authorized=False, reason="LICENCE_REVOKED")))
    response = TestClient(brain.app).post("/api/ea/paper-poll", json={
        "account_id": "123", "symbol": "EURUSD", "bridge_instance": INSTANCE_ID,
        "balance": 10, "equity": 10, "resume_check": True,
    })
    assert response.json() == {"command": "UNAUTHORIZED"}
    assert not brain._ea_authorized("123", expected_instance=INSTANCE_ID)
