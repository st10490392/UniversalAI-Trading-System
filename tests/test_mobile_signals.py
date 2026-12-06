import json
import os
import secrets
import sqlite3
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

import mobile_signals


@pytest.fixture
def lab(monkeypatch, tmp_path):
    path = tmp_path / "paper.db"
    secret = secrets.token_urlsafe(32)
    monkeypatch.setenv("MOBILE_SIGNALS_SECRET", secret)
    monkeypatch.setenv("APP_ENV", "staging")
    monkeypatch.setenv("MOBILE_SIGNALS_ACCOUNT", "verification_lab")
    monkeypatch.setenv("PAPER_STATE_DB", str(path))
    monkeypatch.setenv("DATABASE_URL", "")
    app = FastAPI()
    app.include_router(mobile_signals.router)
    return path, TestClient(app), {"Authorization": "Bearer " + secret}


def sample():
    now = time.time()
    alert = dict(symbol="XAUUSD", side="BUY", entry=2000, stop=1999, target=2003,
                 opened_at=now, volume=123, risk=10)
    return dict(config=dict(mode="paper", paper_mode=True, execution_mode="signal_only"),
                balance=10, positions=[alert], alerts=[alert]*60,
                bias={"XAUUSD": dict(direction="BULLISH", as_of=now,
                       ai=dict(available=True, decision="APPROVE", confidence=.8, commentary="PRIVATE")),
                      "Germany 40": dict(direction="BEARISH", as_of=now-301)})


URL = "/internal/mobile/signals"


def test_read_only_projection(lab):
    path, client, headers = lab
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE engines(account TEXT PRIMARY KEY,state TEXT)")
        db.execute("INSERT INTO engines VALUES (?,?)", ("verification_lab", json.dumps(sample())))
    before = path.read_bytes()
    for _ in range(3):
        r = client.get(URL, headers=headers)
        assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
        dto = r.json()
        assert set(dto) == {"bias", "alerts"}
        assert dto["bias"] == [
            {"symbol": "XAUUSD", "direction": "BULLISH", "stale": False,
             "ai": {"decision": "APPROVE", "confidence": .8}},
            {"symbol": "Germany 40", "direction": "NEUTRAL", "stale": True}]
        assert len(dto["alerts"]) == 50 and len(r.content) <= 32768
        assert all(set(a) == {"symbol", "side", "entry", "stop", "target", "opened_at"} for a in dto["alerts"])
        assert path.read_bytes() == before


def test_absent_state_and_storage(lab):
    path, client, headers = lab
    assert client.get(URL, headers=headers).status_code == 503
    assert not path.exists()
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE engines(account TEXT PRIMARY KEY,state TEXT)")
    before = path.read_bytes()
    assert client.get(URL, headers=headers).status_code == 404
    assert path.read_bytes() == before


def test_auth_and_selection(lab, monkeypatch):
    path, client, headers = lab
    assert client.get(URL).status_code == 401
    assert client.get(URL, headers={"Authorization": secrets.token_hex()}).status_code == 401
    assert client.get(URL + "?account=other", headers=headers).status_code == 400
    assert client.request("GET", URL, headers=headers, json={"account": "other"}).status_code == 400
    for key, value in [("APP_ENV", "test"), ("MOBILE_SIGNALS_ACCOUNT", "other"),
                       ("PAPER_ACCOUNTS_JSON", json.dumps({"verification_lab": {"feed_token_env": "MOBILE_SIGNALS_SECRET"}})),
                       ("OWNER_MASTER_KEY", os.environ["MOBILE_SIGNALS_SECRET"]), ("MOBILE_SIGNALS_SECRET", "")]:
        with monkeypatch.context() as m:
            m.setenv(key, value)
            assert client.get(URL, headers=headers).status_code == 503
    assert not path.exists()


def test_unsafe_engine(lab):
    path, client, headers = lab
    state = sample()
    state["config"]["execution_mode"] = "broker"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE engines(account TEXT PRIMARY KEY,state TEXT)")
        db.execute("INSERT INTO engines VALUES (?,?)", ("verification_lab", json.dumps(state)))
    before = path.read_bytes()
    assert client.get(URL, headers=headers).status_code == 503
    assert path.read_bytes() == before


@pytest.mark.skipif(not os.getenv("GATEWAY_TEST_PG_URL"), reason="requires isolated empty PostgreSQL test database")
def test_postgres_read_only_transaction(lab, monkeypatch, request):
    import psycopg
    _, client, headers = lab
    from psycopg.conninfo import conninfo_to_dict, make_conninfo
    from psycopg import sql
    admin_url = os.environ["GATEWAY_TEST_PG_URL"]
    params = conninfo_to_dict(admin_url)
    assert params.get("host") in ("127.0.0.1", "localhost")
    name = "mobile_test_" + secrets.token_hex(12)
    def database(operation):
        with psycopg.connect(admin_url, autocommit=True) as conn:
            conn.execute(sql.SQL(operation).format(sql.Identifier(name)))
    database("CREATE DATABASE {}")
    request.addfinalizer(lambda: database("DROP DATABASE {}"))
    url = make_conninfo(admin_url, dbname=name)
    monkeypatch.setenv("DATABASE_URL", url)
    with psycopg.connect(url) as db:
        db.execute("CREATE SCHEMA trading_control")
        db.execute("CREATE TABLE trading_control.source(account text,state text)")
        raw = json.dumps(sample())
        db.execute("INSERT INTO trading_control.source VALUES ('verification_lab', %s)", (raw,))
        # Expose the test row only when the reader actually uses a read-only transaction.
        db.execute("""CREATE VIEW trading_control.engines AS SELECT * FROM trading_control.source
                      WHERE current_setting('transaction_read_only') = 'on'""")
    for _ in range(2):
        assert client.get(URL, headers=headers).status_code == 200
    with psycopg.connect(url) as db:
        assert db.execute("SELECT * FROM trading_control.source").fetchall() == [("verification_lab", raw)]
