"""Transactional paper/control storage. MT5 attempt journals stay on the terminal host."""
from contextlib import contextmanager
import os
import re

from pathlib import Path
import sqlite3
import threading

SCHEMA = """
CREATE TABLE IF NOT EXISTS engines(account TEXT PRIMARY KEY, state TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS mobile_license(id TEXT PRIMARY KEY,digest TEXT UNIQUE NOT NULL,
 account TEXT NOT NULL,scope TEXT NOT NULL,expires DOUBLE PRECISION,revoked INTEGER DEFAULT 0,
 device TEXT,login TEXT,server TEXT,generation INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS push_device(license TEXT PRIMARY KEY,token TEXT UNIQUE NOT NULL);
CREATE TABLE IF NOT EXISTS ea_gateway(account TEXT PRIMARY KEY,config TEXT NOT NULL,login TEXT,server TEXT,
 label TEXT,control_digest TEXT UNIQUE,feed_digest TEXT UNIQUE,created DOUBLE PRECISION);
CREATE TABLE IF NOT EXISTS alert_event(seq INTEGER PRIMARY KEY,account TEXT,alert_id TEXT,payload TEXT,
 UNIQUE(account,alert_id));
CREATE TABLE IF NOT EXISTS push_delivery(event BIGINT,license TEXT,generation INTEGER,
 due DOUBLE PRECISION DEFAULT 0,attempts INTEGER DEFAULT 0,PRIMARY KEY(event,license));
"""
_initialized=set()
_init_lock=threading.Lock()


class Row(dict):
    def __getitem__(self,key):
        return tuple(self.values())[key] if isinstance(key,int) else super().__getitem__(key)


def pg_rows(cursor):
    names=[col.name for col in cursor.description or ()]
    return lambda values: Row(zip(names,values))


class Connection:
    def __init__(self,raw,postgres):
        self.raw=raw
        self.postgres=postgres

    def execute(self,sql,args=()):
        return self.raw.execute(sql.replace("?","%s") if self.postgres else sql,args)


@contextmanager
def transaction(lock="licenses"):
    url=os.getenv("DATABASE_URL","").strip()
    if url:
        import psycopg
        raw=psycopg.connect(url,connect_timeout=10,prepare_threshold=None,row_factory=pg_rows)
    else:
        path=os.getenv("PAPER_STATE_DB",Path(__file__).with_name("paper_state.db"))
        raw=sqlite3.connect(path,timeout=10)
        raw.row_factory=sqlite3.Row
    try:
        if url:
            with _init_lock:
                if url not in _initialized:
                    raw.execute("SELECT pg_advisory_xact_lock(1947070601)")
                    raw.execute("CREATE SCHEMA IF NOT EXISTS trading_control")
                    raw.execute("SET LOCAL search_path TO trading_control")
                    for stmt in SCHEMA.replace("seq INTEGER PRIMARY KEY","seq BIGSERIAL PRIMARY KEY").split(";"):
                        if stmt.strip(): raw.execute(stmt)
                    raw.commit()
                    _initialized.add(url)
            raw.execute("SET LOCAL search_path TO trading_control")
            raw.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,7129))",(lock,))
        else:
            raw.executescript(SCHEMA)
            raw.execute("BEGIN IMMEDIATE")
        yield Connection(raw,bool(url))
        raw.commit()
    finally:
        raw.close()


def read_mobile_engine(account):
    """Read an existing engine without running writer initialization or locking code."""
    expected = os.getenv("MOBILE_SIGNALS_ACCOUNT", "")
    if account != expected or not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,63}", account):
        raise ValueError("Invalid mobile account")
    url = os.getenv("DATABASE_URL", "").strip()
    if url:
        import psycopg
        with psycopg.connect(url, connect_timeout=3, prepare_threshold=None) as connection:
            connection.read_only = True  # psycopg starts BEGIN READ ONLY before SELECT
            row = connection.execute(
                "SELECT state FROM trading_control.engines WHERE account=%s", (account,)
            ).fetchone()
    else:
        path = Path(os.getenv("PAPER_STATE_DB", Path(__file__).with_name("paper_state.db")))
        connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)
        try:
            row = connection.execute("SELECT state FROM engines WHERE account=?", (account,)).fetchone()
        finally:
            connection.close()
    return row[0] if row else None
