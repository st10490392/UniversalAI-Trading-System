"""HTTPS polling hub and shared-process MCP transport.

Deploy ``uvicorn phantom_fund.hub_api:app --host 127.0.0.1 --workers 1`` behind
TLS, with MCP clients connected to /mcp/ using a distinct HUB_MCP_TOKEN. Scans
and receiver polling MUST use this one process: a separate stdio MCP server
or multiple uvicorn workers have different in-memory directive caches. This
module does not share caches with the separately running legacy MCP process.
"""
from __future__ import annotations
import hmac
import math
import os
import tomllib
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from fastapi import FastAPI, Header, HTTPException, Query
from pydantic import BaseModel, Field
from starlette.responses import JSONResponse
from .mcp_server import mcp, service
from .shield import AccountProfile, AccountRegistry, canonical_symbol

_mcp_http = mcp.http_app(path="/", stateless_http=True, json_response=True) if mcp is not None else None


@asynccontextmanager
async def _lifespan(app):
    if _mcp_http is None:
        yield
    else:
        async with _mcp_http.lifespan(app):
            yield


app = FastAPI(title="Phantom Fund Signal Hub", version="0.2.0", lifespan=_lifespan)


class _MCPAuth:
    """Account receiver tokens never authorize administrative MCP tools."""
    async def __call__(self, scope, receive, send):
        expected = os.getenv("HUB_MCP_TOKEN", "")
        receiver_tokens = [v for k, v in os.environ.items() if k.startswith("HUB_TOKEN_") and v]
        if not expected or expected in receiver_tokens:
            response = JSONResponse({"detail": "MCP authentication not configured"}, status_code=503)
        else:
            supplied = dict(scope.get("headers", [])).get(b"authorization", b"")
            if not hmac.compare_digest(supplied, b"Bearer " + expected.encode()):
                response = JSONResponse({"detail": "MCP token required"}, status_code=403)
            else:
                await _mcp_http(scope, receive, send)
                return
        await response(scope, receive, send)


if _mcp_http is not None:
    app.mount("/mcp", _MCPAuth())

class Ack(BaseModel):
    signal_id: str = Field(min_length=1, max_length=160)
    status: str = Field(pattern="^(received|submitted|rejected|filled)$")
    detail: str = ""

class Claim(BaseModel):
    signal_id: str = Field(min_length=1, max_length=160)

def _account(token: str | None) -> str:
    if not token:
        raise HTTPException(401, "Bearer token required")
    matches = [k.removeprefix("HUB_TOKEN_").lower() for k, value in os.environ.items()
               if k.startswith("HUB_TOKEN_") and value and hmac.compare_digest(token.encode(), value.encode())]
    if len(matches) == 1:
        return matches[0]
    raise HTTPException(403, "unknown account token")


def _bearer(authorization: str | None) -> str:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "Bearer token required")
    return authorization[7:]

def _profile(account: str) -> AccountProfile:
    config = Path(os.getenv("PHANTOM_ACCOUNTS_FILE", str(Path(__file__).resolve().parents[1] / "config" / "accounts.toml")))
    if not config.is_absolute():
        config = Path(__file__).resolve().parents[1] / config
    try:
        return AccountRegistry.from_toml(config).profile(account)
    except (OSError, KeyError, ValueError, tomllib.TOMLDecodeError) as exc:
        raise HTTPException(403, "account profile unavailable") from exc


def _expiry(raw: str | None) -> datetime | None:
    try:
        result = datetime.fromisoformat(raw or "")
    except (TypeError, ValueError):
        return None
    if result.tzinfo is None or result.utcoffset() is None:
        return None
    return result.astimezone(timezone.utc)

@app.get("/health")
def health(): return {"ok": True, "live_trading_enabled": service.live_enabled}

@app.get("/v1/directives")
def directives(authorization: str | None = Header(default=None), signal_id: str | None = Query(default=None)):
    token = _bearer(authorization)
    account = _account(token)
    profile = _profile(account)
    if not profile.active:
        raise HTTPException(403, "account disabled")
    if not service.live_enabled and not profile.live_trading_enabled and profile.mode != "hub":
        return {"mode": "shadow", "directives": []}

    signals = (list(service.signals.values()) if account == service.profile.account_id
               else list(service.account_signals.get(account, {}).values()))
    if signal_id is not None:
        signals = [signal for signal in signals if signal.get("signal_id") == signal_id]

    now = datetime.now(timezone.utc)
    directives_out = []
    for signal in signals:
        if service.directive_receipt(account, signal.get("signal_id", "")):
            continue
        if signal.get("status") != "approved" or signal.get("receiver_status") in ("filled", "rejected"):
            continue
        if signal.get("account_id") != account or not profile.allows(signal.get("symbol", "")):
            continue
        values = [signal.get(key) for key in ("score", "entry", "stop_loss", "take_profit")]
        if any(not isinstance(value, (int, float)) or isinstance(value, bool) or
               not math.isfinite(value) or value <= 0 for value in values):
            continue
        score, entry, stop, target = values
        side = signal.get("side")
        if not 8 <= score <= 10 or side not in ("long", "short"):
            continue
        if not ((stop < entry < target) if side == "long" else (target < entry < stop)):
            continue
        if not math.isclose(abs(target - entry), 2 * abs(entry - stop), rel_tol=1e-7, abs_tol=1e-9):
            continue
        symbol = canonical_symbol(signal["symbol"])
        broker_symbol = signal.get("broker_symbol", signal["symbol"])
        if canonical_symbol(broker_symbol) != symbol and not str(broker_symbol).startswith(symbol + "."):
            continue
        expires_at = _expiry(signal.get("expires_at"))
        created_at = _expiry(signal.get("created_at"))
        if (expires_at is None or created_at is None or expires_at <= now or
            created_at > now or expires_at <= created_at or expires_at - created_at > timedelta(minutes=15) or
            signal.get("window") not in ("london", "nyse") or not signal.get("signal_id")):
            continue
        if account == service.profile.account_id and signal["signal_id"] in service.executed:
            continue
        executable = bool(account != service.profile.account_id and service.live_enabled is True and profile.live_trading_enabled is True and
                          signal.get("execution_enabled") is True and profile.account_login)
        directives_out.append({
            "signal_id": signal["signal_id"], "account_id": account,
            "account_login": profile.account_login,
            "symbol": symbol, "side": signal["side"],
            "entry": signal["entry"], "stop_loss": signal["stop_loss"], "take_profit": signal["take_profit"],
            "score": float(signal["score"]), "created_at": signal["created_at"],
            "window": signal["window"], "expires_at": expires_at.isoformat(), "currency": profile.currency,
            "risk_fraction": profile.risk_fraction,
            "baseline_equity": profile.balance,
            "account_server": profile.server,
            "max_risk_per_trade": profile.max_risk_per_trade,
            "daily_loss_limit": profile.daily_loss_limit if profile.daily_loss_limit is not None else profile.balance * profile.daily_loss_fraction,
            "max_drawdown_loss": profile.max_drawdown_loss if profile.max_drawdown_loss is not None else profile.balance * profile.max_drawdown_fraction,
            "max_positions": profile.max_positions, "max_trades_per_window": profile.max_trades_per_window,
            "max_spread_risk_fraction": profile.max_spread_risk_fraction,
            "execution_enabled": executable, "execution_owner": "mcp" if account == service.profile.account_id else "receiver", "status": "approved",
        })

    mode = "live" if profile.live_trading_enabled and service.live_enabled else ("hub" if profile.mode == "hub" else "shadow")
    return {"mode": mode, "directives": directives_out}

@app.post("/v1/claim")
def claim(body: Claim, authorization: str | None = Header(default=None)):
    account = _account(_bearer(authorization))
    if account == service.profile.account_id:
        raise HTTPException(409, "MCP owns primary account execution")
    eligible = directives(authorization=authorization, signal_id=body.signal_id)["directives"]
    if not eligible or eligible[0]["execution_enabled"] is not True:
        raise HTTPException(409, "directive not executable or already consumed")
    if not service.claim_directive(account, body.signal_id, "receiver"):
        raise HTTPException(409, "directive already claimed")
    return {"claimed": True, "signal_id": body.signal_id}

@app.post("/v1/ack", status_code=202)
def acknowledge(body: Ack, authorization: str | None = Header(default=None)):
    account = _account(_bearer(authorization))
    profile = _profile(account)
    signal = service.account_signals.get(account, {}).get(body.signal_id)
    if signal is None and profile.account_id == service.profile.account_id:
        signal = service.signals.get(body.signal_id)
    receipt = service.directive_receipt(account, body.signal_id)
    if signal is None and receipt is not None:
        signal = {"account_id": account}
    if signal is None or signal.get("account_id") != account:
        raise HTTPException(404, "unknown account directive")
    # Receipts remain valid after expiry; delayed order outcomes must be recorded.
    if signal.get("receiver_status") in ("filled", "rejected") and signal["receiver_status"] != body.status:
        raise HTTPException(409, "directive already finalized")
    try:
        service.acknowledge_directive(account, body.signal_id, body.status, body.detail)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    signal["receiver_status"] = body.status
    signal["receiver_detail"] = body.detail
    return {"accepted": True, "account_status": body.status}
