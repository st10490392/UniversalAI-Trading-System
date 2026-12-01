"""Server-to-server EA gateway: the CodePhantom API provisions and controls
engine accounts. Clients never reach this router; it is authenticated with a
deployment secret, the same style as the mobile signal projection.

Risk caps stay authoritative: RESUME_TRADING never clears a cap lock.
"""
import hmac
import json
import os
import re
import secrets
import time
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator

from control_storage import transaction
from engine_registry import ACCOUNT_KEY, accounts as registry_accounts, config as account_config, digest, provisioned, provisioned_digests

router = APIRouter()
NO_STORE = {"Cache-Control": "no-store"}
SECRET_PATTERN = r"[A-Za-z0-9_-]{32,128}"
DEFAULT_CONFIG = "config/family_demo_mt5.json"
MAX_HISTORY = 200
# One secret serves the server-to-server surfaces (provisioning, commands,
# telemetry and the master feed broadcast). Both names are accepted so Railway
# and the master bridge can use whichever the deployment already has.
INTERNAL_SECRET_NAMES = ("EA_GATEWAY_SECRET", "MOBILE_SIGNALS_SECRET")

CAP_LOCKS = {"MAX_DRAWDOWN", "DAILY_LOSS", "EMERGENCY"}


def fail(status, detail="EA gateway unavailable"):
    raise HTTPException(status, detail, headers=NO_STORE)


def internal_secret() -> str:
    for name in INTERNAL_SECRET_NAMES:
        value = os.getenv(name, "")
        if re.fullmatch(SECRET_PATTERN, value):
            return value
    return ""


def verified_gateway(authorization: str = Header(default="")):
    secret = internal_secret()
    if os.getenv("APP_ENV") not in ("staging", "production"):
        fail(503)
    if not secret:
        fail(503)
    # The internal secret may serve the internal surfaces above, but never an
    # account role credential or another service secret.
    if any(v == secret for k, v in os.environ.items() if k not in INTERNAL_SECRET_NAMES and v):
        fail(503)
    digest_used = provisioned_digests()
    if digest(secret) in digest_used:
        fail(503)
    if not hmac.compare_digest(authorization.encode(), ("Bearer " + secret).encode()):
        fail(401)
    return secret


class Payload(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Provision(Payload):
    account_key: str = Field(min_length=3, max_length=64)
    account_label: str = Field(min_length=1, max_length=80)
    mt5_account_id: str = Field(min_length=1, max_length=32)
    mt5_server: str = Field(min_length=1, max_length=80)
    platform: Literal["MT5"]
    execution_mode: Literal["broker"]
    risk_mode: Literal["percent", "fixed_usd"]
    risk_value: float = Field(gt=0, le=0.75)
    daily_loss_cap_pct: float = Field(gt=0, le=2.5)
    max_dd_cap_pct: float = Field(gt=0, le=7.5)
    starting_balance: float = Field(gt=0, le=10_000_000)


def profile_template():
    """Resolve the paper profile template and its absolute path.

    The absolute path is stored on the account so the engine reads the same
    file regardless of the server's working directory.
    """
    path = Path(os.getenv("EA_ENGINE_CONFIG", DEFAULT_CONFIG))
    if not path.is_absolute():
        path = Path(__file__).resolve().parent / path
    try:
        profile = json.loads(path.read_text())
    except (OSError, ValueError):
        fail(503, "Engine profile unavailable")
    if profile.get("paper_mode") is not True or not profile.get("profile"):
        fail(409, "Engine profile is not a paper profile")
    return profile, str(path)


def license_valid(db, account, login, server):
    return db.execute(
        """SELECT 1 FROM mobile_license WHERE account=? AND login=? AND server=? AND revoked=0
           AND scope IN ('EA_ONLY','FULL_ACCESS') AND (expires IS NULL OR expires>?)""",
        (account, login, server, time.time())).fetchone() is not None


@router.post("/internal/ea/provision", include_in_schema=False, dependencies=[Depends(verified_gateway)])
def provision(data: Provision):
    from paper_control import state
    if not ACCOUNT_KEY.fullmatch(data.account_key):
        fail(422, "Invalid engine account key")
    if not data.mt5_account_id.isdecimal():
        fail(422, "MT5 account id must be numeric")
    from mt5_live_adapter import real_allowed
    if "demo" not in data.mt5_server.lower() and not real_allowed():
        fail(403, "Demo server required")
    existing = account_config(data.account_key)
    if existing:
        if (existing.get("login"), existing.get("server")) != (data.mt5_account_id, data.mt5_server):
            fail(409, "Engine account is bound to a different MT5 account")
        caps = dict(max_dd_cap_pct=data.max_dd_cap_pct, max_drawdown_cap_pct=data.max_dd_cap_pct)
        if data.risk_mode == "fixed_usd":
            caps.update(risk_amount_usd=data.risk_value, daily_loss_cap_usd=data.daily_loss_cap_pct)
        else:
            caps.update(risk_pct=data.risk_value, daily_loss_cap_pct=data.daily_loss_cap_pct)
        with transaction(lock="engine:" + data.account_key) as db:
            row = db.execute("SELECT state FROM engines WHERE account=?", (data.account_key,)).fetchone()
            if row:
                engine = json.loads(row[0])
                engine["config"].update(caps)
                db.execute("UPDATE engines SET state=? WHERE account=?", (json.dumps(engine, allow_nan=False), data.account_key))
        return JSONResponse({"account": data.account_key, "created": False, "caps": caps}, headers=NO_STORE)

    profile, template_path = profile_template()
    cfg = dict(profile=profile["profile"], config=template_path,
               starting_balance=data.starting_balance, provisioned=True,
               login=data.mt5_account_id, server=data.mt5_server, label=data.account_label)
    control = "uai_ct_" + secrets.token_urlsafe(32)
    feed = "uai_ft_" + secrets.token_urlsafe(32)
    taken = [v.get("control_digest") for v in provisioned().values()] + [v.get("feed_digest") for v in provisioned().values()]
    if digest(control) in taken or digest(feed) in taken or digest(control) == digest(feed):
        fail(409, "Engine account credential collision")
    with transaction(lock="registry") as db:
        db.execute(
            "INSERT INTO ea_gateway(account,config,login,server,label,control_digest,feed_digest,created) VALUES(?,?,?,?,?,?,?,?)",
            (data.account_key, json.dumps({k: v for k, v in cfg.items() if k != "starting_balance"}, allow_nan=False),
             data.mt5_account_id, data.mt5_server, data.account_label, digest(control), digest(feed), time.time()))
    caps = dict(account_currency="USD", execution_mode=data.execution_mode,
                max_dd_cap_pct=data.max_dd_cap_pct, max_drawdown_cap_pct=data.max_dd_cap_pct,
                # Off by default: the deterministic gate, sessions and caps still
                # apply, and a deployment or account can opt in per account.
                ai_gate_enforce=os.getenv("EA_AI_GATE", "false").lower() == "true")
    if data.risk_mode == "fixed_usd":
        caps.update(risk_amount_usd=data.risk_value, daily_loss_cap_usd=data.daily_loss_cap_pct)
    else:
        caps.update(risk_pct=data.risk_value, daily_loss_cap_pct=data.daily_loss_cap_pct)
    live = dict(cfg, control_digest=digest(control), feed_digest=digest(feed))
    with state(data.account_key, live) as engine:
        engine["config"].update(caps)
        engine["registration"] = dict(login=data.mt5_account_id, server=data.mt5_server, enabled=False, started=time.time())
    return JSONResponse({"account": data.account_key, "created": True, "control_token": control,
                         "feed_token": feed, "caps": caps}, headers=NO_STORE)


def engine_for(account: str):
    cfg = account_config(account)
    if not cfg:
        fail(404, "Engine account unavailable")
    return cfg



@router.post("/internal/ea/accounts/{account}/commands/{command}", include_in_schema=False,
             dependencies=[Depends(verified_gateway)])
def command(account: str, command: Literal["PAUSE_TRADING", "RESUME_TRADING", "EMERGENCY_STOP"]):
    from paper_control import flatten, state
    cfg = engine_for(account)
    if not cfg.get("login") or not cfg.get("server"):
        fail(409, "Engine account has no MT5 binding")
    now = time.time()
    with transaction(lock="licenses") as db:
        if not license_valid(db, account, cfg["login"], cfg["server"]):
            fail(403, "No active EA licence for this engine account")
    with transaction(lock="engine:" + account) as db:
        if db.execute("SELECT 1 FROM engines WHERE account=?", (account,)).fetchone() is None:
            fail(404, "Engine account has no state yet")
    with state(account, cfg) as s:
        if command == "EMERGENCY_STOP":
            flatten(s, "EMERGENCY", now)
        elif command == "PAUSE_TRADING":
            if s["locked"] not in (None, "PAUSED"):
                return JSONResponse({"account": account, "applied": False, "locked": s["locked"],
                                     "positions": s["positions"]}, headers=NO_STORE)
            s["locked"] = "PAUSED"
        else:
            if s["locked"] in CAP_LOCKS:
                fail(409, "Risk cap lock cannot be cleared by a command")
            s["locked"] = None
        return JSONResponse({"account": account, "applied": True, "command": command,
                             "locked": s["locked"], "positions": s["positions"]}, headers=NO_STORE)


@router.get("/internal/ea/accounts/{account}/telemetry", include_in_schema=False,
            dependencies=[Depends(verified_gateway)])
def telemetry(account: str):
    from paper_control import equity, risk, rollover
    cfg = engine_for(account)
    now = time.time()
    with transaction(lock="engine:" + account) as db:
        row = db.execute("SELECT state FROM engines WHERE account=?", (account,)).fetchone()
        if not row:
            fail(404, "Engine account has no state yet")
        s = json.loads(row[0])
        rollover(s, now)
        daily, dd = risk(s, now)
        db.execute("UPDATE engines SET state=? WHERE account=?", (json.dumps(s, allow_nan=False), account))
    quotes = s.get("quotes", {})
    reg = s.get("registration") or {}
    stamps = [v["timestamp"] for v in quotes.values()]
    heartbeat = s.get("heartbeat_at") or max(stamps, default=None)
    return JSONResponse({
        "account": account, "profile": s["profile"], "paper_mode": s["config"].get("paper_mode") is True,
        "execution_mode": s["config"].get("execution_mode"), "broker_execution_requested": bool(reg.get("enabled")),
        "login": reg.get("login"), "server": reg.get("server"), "balance": s["balance"], "equity": equity(s),
        "floating_pnl": equity(s) - s["balance"], "daily_loss_pct": daily, "drawdown_pct": dd, "locked": s["locked"],
        "positions": s["positions"][:50], "positions_count": len(s["positions"]),
        "closed_trades": s["history"][-MAX_HISTORY:], "closed_trades_count": len(s["history"]),
        "last_heartbeat_at": heartbeat,
        "heartbeat_age_seconds": None if heartbeat is None else max(0., now - heartbeat),
        "quote_age_seconds": min([now - v["timestamp"] for v in quotes.values()], default=None),
        "ai_gate_enforce": s["config"].get("ai_gate_enforce", False),
        "caps": {k: s["config"].get(k) for k in ("risk_pct", "daily_loss_cap_pct", "daily_loss_cap_usd",
                                                 "max_dd_cap_pct", "risk_amount_usd", "ai_gate_enforce")},
    }, headers=NO_STORE)


@router.get("/internal/ea/accounts/{account}/execution-plan", include_in_schema=False,
            dependencies=[Depends(verified_gateway)])
def execution_plan(account: str, mt5_account_id: str = Query(..., min_length=1, max_length=32),
                   mt5_server: str = Query(..., min_length=1, max_length=80)):
    """The plan a user's own bridge executes against, by their MT5 login/server.

    Authorization is the licence bound to that MT5 identity, not a shared
    account token, so any broker account can poll its own plan. Orders stay
    demo-only unless the operator flag allows real accounts.
    """
    from mt5_live_adapter import real_allowed
    from paper_control import equity, risk, rollover
    cfg = engine_for(account)
    if ACCOUNT_KEY.fullmatch(mt5_account_id) is None or not re.fullmatch(r"[A-Za-z0-9 ._-]{1,80}", mt5_server):
        fail(422, "Invalid MT5 account id")
    if "demo" not in mt5_server.lower() and not real_allowed():
        fail(403, "Demo server required")
    now = time.time()
    with transaction(lock="licenses") as db:
        if not license_valid(db, account, mt5_account_id, mt5_server):
            fail(403, "No active EA licence for this engine account")
    with transaction(lock="engine:" + account) as db:
        row = db.execute("SELECT state FROM engines WHERE account=?", (account,)).fetchone()
        if not row:
            fail(404, "Engine account has no state yet")
        s = json.loads(row[0])
        rollover(s, now)
        risk(s, now)
        db.execute("UPDATE engines SET state=? WHERE account=?", (json.dumps(s, allow_nan=False), account))
    reg = s.get("registration") or {}
    enabled = bool(reg.get("enabled") and reg.get("login") == mt5_account_id and reg.get("server") == mt5_server
                   and not s["locked"])
    return JSONResponse({
        "account": account, "registered": True, "enabled": enabled, "login": mt5_account_id, "server": mt5_server,
        "locked": s["locked"], "equity": equity(s), "balance": s["balance"],
        "symbols": sorted({v["symbol"] for v in s["config"]["setups"] if v["enabled"]}),
        "positions": s["positions"] if enabled else [],
        "risk": {k: s["config"].get(k) for k in ("risk_pct", "daily_loss_cap_pct", "daily_loss_cap_usd",
                                                 "max_dd_cap_pct", "risk_amount_usd")},
        "last_heartbeat_at": s.get("heartbeat_at"),
    }, headers=NO_STORE)

class FeedQuote(Payload):
    symbol: str = Field(min_length=1, max_length=40)
    timestamp: float = Field(gt=0)
    bid: float = Field(gt=0)
    ask: float = Field(gt=0)
    cash_per_price_unit: float = Field(gt=0)
    volume_min: float = Field(gt=0)
    volume_step: float = Field(gt=0)
    volume_max: float = Field(gt=0)

    @model_validator(mode="after")
    def valid(self):
        if self.ask < self.bid or self.volume_max < self.volume_min:
            raise ValueError("invalid broker quote or volume grid")
        return self


class FeedBar(Payload):
    open: float | None = Field(default=None, gt=0)
    tick_volume: int | None = Field(default=None, ge=0)
    time: int = Field(gt=0)
    high: float = Field(gt=0)
    low: float = Field(gt=0)
    close: float = Field(gt=0)

    @model_validator(mode="after")
    def bounds(self):
        if not self.low <= self.close <= self.high:
            raise ValueError("Invalid candle")
        return self


class FeedBars(Payload):
    M5: list[FeedBar] | None = Field(default=None, max_length=500)
    H1: list[FeedBar] | None = Field(default=None, max_length=500)
    H4: list[FeedBar] = Field(min_length=50, max_length=500)
    D1: list[FeedBar] = Field(min_length=20, max_length=500)
    M15: list[FeedBar] = Field(min_length=1, max_length=500)



def engine_state(account: str, cfg):
    """One account's ledger: marked equity, enforced caps, live metrics."""
    from paper_control import equity, risk, rollover
    now = time.time()
    with transaction(lock="engine:" + account) as db:
        row = db.execute("SELECT state FROM engines WHERE account=?", (account,)).fetchone()
        if not row:
            return None
        s = json.loads(row[0])
        rollover(s, now)
        daily, dd = risk(s, now)
        db.execute("UPDATE engines SET state=? WHERE account=?", (json.dumps(s, allow_nan=False), account))
    reg = s.get("registration") or {}
    return dict(account=account, profile=s["profile"],
                execution_mode=s["config"].get("execution_mode"),
                signal_only=s["config"].get("execution_mode") == "signal_only",
                symbols=sorted({v["symbol"] for v in s["config"]["setups"] if v["enabled"]}),
                enabled_setups=[v["id"] for v in s["config"]["setups"] if v["enabled"]],
                balance=s["balance"], equity=equity(s), floating_pnl=equity(s) - s["balance"],
                daily_loss_pct=daily, drawdown_pct=dd, locked=s["locked"],
                positions_count=len(s["positions"]), closed_trades_count=len(s["history"]),
                last_heartbeat_at=s.get("heartbeat_at"), login=reg.get("login"), server=reg.get("server"),
                broker_execution_requested=bool(reg.get("enabled")),
                ai_gate_enforce=s["config"].get("ai_gate_enforce", False))


@router.get("/internal/ea/accounts", include_in_schema=False, dependencies=[Depends(verified_gateway)])
def list_accounts():
    """Every account the service runs right now, active or shadowed."""
    rows = []
    for account, cfg in registry_accounts().items():
        summary = engine_state(account, cfg) if cfg else None
        rows.append(summary or {"account": account, "registered": False,
                                "symbols": sorted({v["symbol"] for v in (cfg or {}).get("setups", []) if v["enabled"]})})
    return JSONResponse({"accounts": rows}, headers=NO_STORE)


@router.get("/internal/ea/feed-symbols", include_in_schema=False, dependencies=[Depends(verified_gateway)])
def feed_symbols():
    """Union of tracked symbols, so one master feed covers the whole portfolio."""
    symbols = set()
    for account, cfg in registry_accounts().items():
        summary = engine_state(account, cfg) if cfg else None
        symbols.update((summary or {}).get("symbols") or
                       {v["symbol"] for v in (cfg or {}).get("setups", []) if v["enabled"]})
    return JSONResponse({"symbols": sorted(symbols)}, headers=NO_STORE)


def fan_out(payload, apply):
    """Run one feed payload on every account; skip accounts that do not track it.

    The paper-profile check belongs to the ledger itself (`state()` refuses a
    non-paper profile), so an account with no stored state is simply skipped.
    """
    applied, skipped = [], []
    for account, cfg in registry_accounts().items():
        if not cfg:
            continue
        try:
            applied.append({"account": account, **apply(account, cfg, payload)})
        except HTTPException as exc:
            skipped.append({"account": account, "status": exc.status_code, "reason": exc.detail})
        except (KeyError, ValueError, TypeError) as exc:
            # A malformed registry row must not fail the feed for other accounts.
            skipped.append({"account": account, "status": 409,
                            "reason": "Engine account configuration is incomplete: " + str(exc)})
    return JSONResponse({"applied": applied, "skipped": skipped}, headers=NO_STORE)


@router.post("/internal/ea/feed/quote", include_in_schema=False, dependencies=[Depends(verified_gateway)])
def broadcast_quote(data: FeedQuote):
    """One broker tick marks equity, enforces exits and hearts every account."""
    from paper_control import ingest_quote
    return fan_out(data, lambda account, cfg, payload: ingest_quote(account, payload, cfg))


@router.post("/internal/ea/feed/bars/{symbol}", include_in_schema=False, dependencies=[Depends(verified_gateway)])
def broadcast_bars(symbol: str, data: FeedBars):
    """One closed-bar batch produces each account's own validated signal."""
    from paper_control import ingest_bias
    return fan_out(data, lambda account, cfg, payload: ingest_bias(account, symbol, payload, cfg, review=False))
