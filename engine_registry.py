"""Engine account registry: environment provisioned accounts plus dynamically
provisioned ones persisted in the control store.

Nothing here hard-codes an account name. Environment provisioned accounts come
from PAPER_ACCOUNTS_JSON; accounts created by the CodePhantom gateway are
persisted in the ea_gateway table with bearer-token digests (never plaintext).
"""
import hashlib
import json
import os
import re
import secrets
import sqlite3
from pathlib import Path

from control_storage import transaction

ACCOUNT_KEY = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}")
ROLE_ROLES = ("control", "feed")


def env_accounts():
    try:
        registry = json.loads(os.getenv("PAPER_ACCOUNTS_JSON", "{}"))
    except ValueError:
        return {}
    return registry if isinstance(registry, dict) else {}


def provisioned():
    with transaction(lock="registry") as db:
        rows = db.execute("SELECT account,config,login,server,label,control_digest,feed_digest,created FROM ea_gateway").fetchall()
    out = {}
    for row in rows:
        try:
            cfg = json.loads(row["config"])
        except (TypeError, ValueError):
            continue
        cfg = dict(cfg, provisioned=True, login=row["login"], server=row["server"], label=row["label"])
        cfg["control_digest"] = row["control_digest"]
        cfg["feed_digest"] = row["feed_digest"]
        out[row["account"]] = cfg
    return out


def provisioned_digests():
    """Bearer digests of gateway accounts, read without writer initialization.

    Read-only on purpose: the mobile projection must not create or touch the
    control store, so a read here never runs the writer schema or a lock.
    """
    url = os.getenv("DATABASE_URL", "").strip()
    if url:
        import psycopg
        try:
            with psycopg.connect(url, connect_timeout=3, prepare_threshold=None) as connection:
                connection.read_only = True  # psycopg starts BEGIN READ ONLY before SELECT
                rows = connection.execute("SELECT control_digest,feed_digest FROM trading_control.ea_gateway").fetchall()
        except psycopg.errors.UndefinedTable:
            return []
    else:
        path = Path(os.getenv("PAPER_STATE_DB", Path(__file__).with_name("paper_state.db")))
        if not path.exists():
            return []
        connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)
        try:
            rows = connection.execute("SELECT control_digest,feed_digest FROM ea_gateway").fetchall()
        except sqlite3.OperationalError:
            rows = []  # a control store without gateway accounts yet
        finally:
            connection.close()
    return [value for row in rows for value in row if value]


def config(account: str):
    """Resolve an engine account's configuration, environment or provisioned."""
    if not ACCOUNT_KEY.fullmatch(account or ""):
        return None
    env = env_accounts().get(account)
    if env:
        return dict(env, provisioned=False)
    return provisioned().get(account)


def accounts():
    merged = dict(env_accounts())
    merged.update(provisioned())
    return merged


def secret_values():
    """Values of server secret variables, used to reject one credential serving two roles."""
    names = [k for k, v in os.environ.items() if v and k.endswith(("_SECRET", "_KEY", "_TOKEN"))]
    return {os.environ[k] for k in names}


def digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def bearer(authorization: str) -> str:
    prefix = "Bearer "
    return authorization[len(prefix):] if authorization.startswith(prefix) else ""


def token_valid(cfg, role: str, authorization: str) -> bool:
    """Bearer check for either provisioning style; a secret must serve exactly one account role."""
    presented = bearer(authorization)
    if not presented:
        return False
    if cfg.get("provisioned"):
        want = cfg.get(role + "_digest")
        if not want or digest(presented) != want:
            return False
        used = provisioned_digests()
        if used.count(want) != 1 or digest(presented) in {digest(v) for v in secret_values()}:
            return False
        return True
    env_name = cfg.get(role + "_token_env", "")
    token = os.getenv(env_name, "")
    if not env_name or not token or not secrets.compare_digest(presented.encode(), token.encode()):
        return False
    tokens = [os.getenv(v.get(k + "_token_env", ""), "") for v in accounts().values() for k in ROLE_ROLES]
    return tokens.count(token) == 1

