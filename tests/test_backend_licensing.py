"""license-check.v1 client: strict validation, fail-closed behavior, caching.

Every transport is fake here; no test can reach a deployed backend.
"""
import logging
import time
from datetime import datetime, timedelta, timezone

import pytest

import backend_licensing as licensing

INSTANCE_ID = "0b5e1c2d-3e4f-4a5b-8c9d-0e1f2a3b4c5d"
OTHER_INSTANCE = "11111111-1111-1111-1111-111111111111"


def answer(*, authorized=True, reason="AUTHORIZED", instance_id=INSTANCE_ID, account_type="DEMO"):
    now = datetime.now(timezone.utc)
    return {"data": {
        "schema_version": 1, "checked_at": now.isoformat(),
        "fresh_until": (now + timedelta(seconds=300)).isoformat(),
        "authorized": authorized, "reason": reason, "instance_id": instance_id,
        "account_type": account_type, "mode": "PAPER", "connectivity": "ONLINE",
        "licence_status": "ACTIVE" if authorized else reason, "expires_at": None,
        "entitlements": ["ea.monitoring"] if authorized else [], "ea_entitled": authorized,
        "paper_trading_permitted": authorized and account_type == "DEMO", "live_trading_permitted": False,
    }}


def transport(status, body, *, raises=None):
    def post(url, headers, body_, timeout):
        if raises:
            raise raises
        assert url.endswith("/api/v1/integrations/license/check")
        assert headers["X-CP-Integration-Key"]  # sent, never logged by the client
        assert timeout > 0
        return status, body
    return post


def client(status=200, body=None, *, raises=None):
    return licensing.LicenseClient(transport(status, body or answer(), raises=raises))


def test_configured_backend_is_required_and_never_defaulted_to_allowed(monkeypatch):
    monkeypatch.delenv("CODEPHANTOM_BACKEND_URL", raising=False)
    monkeypatch.delenv("CP_ENGINE_KEY", raising=False)
    c = client()
    assert c.check(instance_id=INSTANCE_ID).authorized is False
    assert c.check(instance_id=INSTANCE_ID)["reason"] == licensing.UNAUTHORIZED


def test_authorized_demo_account_may_open_paper_positions():
    reply = client().check(instance_id=INSTANCE_ID)
    assert reply.authorized and reply.paper_permitted and reply.live_permitted is False


@pytest.mark.parametrize("reason", ["LICENCE_EXPIRED", "LICENCE_REVOKED", "LICENCE_SUSPENDED",
                                    "LICENCE_NOT_ACTIVE", "LICENCE_NOT_FOUND", "NOT_ENTITLED",
                                    "EA_INSTANCE_NOT_ACTIVE"])
def test_every_refusal_reason_blocks_new_entries(reason, monkeypatch):
    monkeypatch.setenv("CODEPHANTOM_BACKEND_URL", "https://backend.test.internal")
    monkeypatch.setenv("CP_ENGINE_KEY", "cpk_test_only")
    refused = client(403, answer(authorized=False, reason=reason)).check(instance_id=INSTANCE_ID)
    assert refused.authorized is False and refused.paper_permitted is False
    assert refused["reason"] == reason


def test_instance_binding_drives_authorization_and_is_per_instance():
    c = client()
    assert c.check(instance_id=INSTANCE_ID).authorized is True
    # A cached answer for one instance is never reused for another.
    c._post = transport(403, answer(authorized=False, reason="LICENCE_REVOKED", instance_id=OTHER_INSTANCE))
    assert c.check(instance_id=OTHER_INSTANCE).authorized is False
    assert c.check(instance_id=INSTANCE_ID).authorized is True  # its own cached answer
    assert c.check(instance_id=OTHER_INSTANCE)["reason"] == "LICENCE_REVOKED"


def test_an_answer_about_a_different_instance_is_never_reused():
    refused = client(200, answer(instance_id=OTHER_INSTANCE)).check(instance_id=INSTANCE_ID)
    assert refused.authorized is False and refused["reason"] == licensing.UNAUTHORIZED


def test_masked_login_selector_requires_a_masked_login():
    c = client()
    assert c.check(account={"login_masked": "***1234", "server": "Deriv-Demo"}).authorized is True
    assert c.check(account={"login_masked": "1234567"}).authorized is False  # a full login is refused
    assert c.check(account={"login_masked": "***1234", "server": "x" * 200}).authorized is False
    assert c.check().authorized is False


def test_an_expired_local_sqlite_licence_cannot_authorize_anything(tmp_path, monkeypatch):
    """brain.py's historic licenses table is never consulted for trading."""
    monkeypatch.setenv("EA_INSTANCE_IDS_JSON", "{}")  # no backend binding at all
    import brain
    monkeypatch.setattr(brain, "DB_PATH", tmp_path / "accounts.db")
    brain.init_db()
    with brain._connect() as conn:
        conn.execute("INSERT INTO licenses(license_key,owner_name,is_active,bound_account_id,bound_device_id)"
                     " VALUES('UAI-AAAA-AAAA-AAAA-AAAA','owner',1,'123','device-uuid-001')")
        conn.commit()
    # The old local check still reports the historic row as valid...
    assert brain._valid_license("UAI-AAAA-AAAA-AAAA-AAAA", "123", "device-uuid-001") is True
    # ...and it grants nothing: no backend instance binding means no authorization.
    assert brain._ea_authorized("123", "device-uuid-001") is False


@pytest.mark.parametrize("body", [
    {"data": {}},
    {"data": {"schema_version": 2, "instance_id": INSTANCE_ID, "authorized": True, "reason": "AUTHORIZED"}},
    {"data": {"schema_version": 1, "instance_id": INSTANCE_ID, "authorized": True, "reason": "MAYBE"}},
    {"data": {"schema_version": 1, "instance_id": INSTANCE_ID, "authorized": True, "reason": "AUTHORIZED",
              "live_trading_permitted": True}},  # never trusted: the contract forbids live
    {"data": {"schema_version": 1, "instance_id": INSTANCE_ID, "authorized": True, "reason": "AUTHORIZED",
              "fresh_until": "not-a-time"}},
    {"data": {"schema_version": 1, "instance_id": INSTANCE_ID, "authorized": True, "reason": "AUTHORIZED",
              "fresh_until": "2999-01-01T00:00:00+00:00"}},  # window longer than the contract allows
    {"unexpected": True},
    "not even a dict",
])
def test_malformed_or_over_trusting_responses_fail_closed(body, monkeypatch):
    monkeypatch.setenv("CODEPHANTOM_BACKEND_URL", "https://backend.test.internal")
    monkeypatch.setenv("CP_ENGINE_KEY", "cpk_test_only")
    assert client(200, body).check(instance_id=INSTANCE_ID).authorized is False


@pytest.mark.parametrize("status", [400, 404, 409, 500, 503])
def test_backend_errors_are_not_authorization(status, monkeypatch):
    monkeypatch.setenv("CODEPHANTOM_BACKEND_URL", "https://backend.test.internal")
    monkeypatch.setenv("CP_ENGINE_KEY", "cpk_test_only")
    assert client(status, {"error": {"code": "E"}}).check(instance_id=INSTANCE_ID).authorized is False


def test_a_timeout_or_connection_failure_is_not_authorization(monkeypatch):
    import requests
    monkeypatch.setenv("CODEPHANTOM_BACKEND_URL", "https://backend.test.internal")
    monkeypatch.setenv("CP_ENGINE_KEY", "cpk_test_only")
    assert client(raises=requests.Timeout("slow")).check(instance_id=INSTANCE_ID).authorized is False
    assert client(raises=OSError("unreachable")).check(instance_id=INSTANCE_ID).authorized is False


def test_a_revoked_integration_key_invalidates_every_cached_answer(monkeypatch):
    monkeypatch.setenv("CODEPHANTOM_BACKEND_URL", "https://backend.test.internal")
    monkeypatch.setenv("CP_ENGINE_KEY", "cpk_test_only")
    trusted = licensing.LicenseClient(transport(200, answer()))
    assert trusted.check(instance_id=INSTANCE_ID).authorized is True
    # The cache is trusted until fresh_until; once it lapses the next call
    # reaches the backend, and a revoked credential clears every answer.
    trusted._cache["instance:" + INSTANCE_ID] = (answer()["data"], time.time() - 1)
    trusted._post = transport(401, {"error": {"code": "INTEGRATION_KEY_INVALID"}})
    assert trusted.check(instance_id=INSTANCE_ID).authorized is False
    assert trusted._cache == {} and trusted.retired_credential() is True
    # A retired credential refuses even without a new request.
    assert trusted.check(instance_id=OTHER_INSTANCE).authorized is False


def test_cache_is_bounded_and_refreshed_before_it_expires(monkeypatch):
    monkeypatch.setenv("CODEPHANTOM_BACKEND_URL", "https://backend.test.internal")
    monkeypatch.setenv("CP_ENGINE_KEY", "cpk_test_only")
    monkeypatch.setenv("LICENSE_CHECK_FRESHNESS_SECONDS", "300")
    calls = []

    def post(url, headers, body, timeout):
        calls.append(body)
        return 200, answer()

    c = licensing.LicenseClient(post)
    assert c.check(instance_id=INSTANCE_ID).authorized is True
    assert c.check(instance_id=INSTANCE_ID).authorized is True
    assert len(calls) == 1  # served from cache

    monkeypatch.setenv("LICENSE_CHECK_FRESHNESS_SECONDS", "400")  # above the contract maximum
    assert licensing.cache_seconds() == licensing.MAX_CACHE_SECONDS

    stamp = time.time() - licensing.MAX_CACHE_SECONDS - 1
    c._cache["instance:" + INSTANCE_ID] = (answer()["data"], stamp)
    assert c.check(instance_id=INSTANCE_ID).authorized is True
    assert len(calls) == 2  # refreshed, never trusted past the window

    c.invalidate(INSTANCE_ID)
    assert c._cache == {}


def test_credentials_never_appear_in_logs_or_answers(caplog, monkeypatch):
    monkeypatch.setenv("CODEPHANTOM_BACKEND_URL", "https://backend.test.internal")
    monkeypatch.setenv("CP_ENGINE_KEY", "cpk_secret_never_logged")
    with caplog.at_level(logging.WARNING, logger="codephantom.licensing"):
        client(500, {"error": {"code": "E"}}).check(instance_id=INSTANCE_ID)
    joined = " ".join(record.message for record in caplog.records)
    assert "cpk_secret_never_logged" not in joined
    assert "backend.test.internal" not in joined
    assert INSTANCE_ID in joined


def test_answer_never_reports_live_permission():
    reply = client().check(instance_id=INSTANCE_ID)
    assert reply.live_permitted is False
    assert reply["entitlements"] == ["ea.monitoring"]


def test_forbidden_status_never_grants_authorization():
    assert not client(403, answer()).check(instance_id=INSTANCE_ID).authorized


@pytest.mark.parametrize("expired_field", ["fresh_until", "expires_at"])
def test_expired_backend_deadline_never_starts_a_new_cache_window(expired_field):
    reply = answer()
    past = datetime.now(timezone.utc) - timedelta(seconds=5)
    reply["data"]["checked_at"] = (past - timedelta(seconds=10)).isoformat()
    reply["data"]["fresh_until"] = (past + timedelta(seconds=30)).isoformat()
    reply["data"][expired_field] = past.isoformat()
    assert not client(200, reply).check(instance_id=INSTANCE_ID).authorized
