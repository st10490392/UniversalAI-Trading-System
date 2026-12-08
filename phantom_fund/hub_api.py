"""HTTPS polling hub for approved directives and secondary MT5 accounts."""
from __future__ import annotations
import hmac
import os
import tomllib
from pathlib import Path
from fastapi import FastAPI, Header, HTTPException, Query
from pydantic import BaseModel, Field
from .mcp_server import service
from .shield import lot_size_for_risk

app = FastAPI(title="Phantom Fund Signal Hub", version="0.1.0")

class Ack(BaseModel):
    signal_id: str = Field(min_length=1, max_length=160)
    status: str = Field(pattern="^(received|rejected|filled)$")
    detail: str = ""

def _account(token: str | None) -> str:
    configured = {k.removeprefix("HUB_TOKEN_"): v for k, v in os.environ.items() if k.startswith("HUB_TOKEN_") and v}
    if not token:
        raise HTTPException(401, "Bearer token required")
    for name, value in configured.items():
        if hmac.compare_digest(token, value): return name
    raise HTTPException(403, "unknown account token")

def _account_risk(account: str) -> tuple[float, float, float | None, tuple[str, ...] | None]:
    config = Path(os.getenv("PHANTOM_ACCOUNTS_FILE", "config/accounts.toml"))
    if config.exists():
        values = tomllib.loads(config.read_text(encoding="utf-8")).get("accounts", {}).get(account)
        if values:
            return (float(values.get("balance", 5000)), float(values.get("risk_fraction", .0025)),
                    float(values["max_risk_per_trade"]) if values.get("max_risk_per_trade") is not None else None,
                    tuple(values["allowed_symbols"]) if values.get("allowed_symbols") is not None else None)
    return (float(os.getenv(f"HUB_BALANCE_{account}", "5000")),
            float(os.getenv(f"HUB_RISK_FRACTION_{account}", "0.0025")), None, None)

@app.get("/health")
def health(): return {"ok": True, "live_trading_enabled": service.live_enabled}

@app.get("/v1/directives")
def directives(authorization: str | None = Header(default=None), signal_id: str | None = Query(default=None)):
    token = authorization.removeprefix("Bearer ") if authorization else None
    _account(token)
    if not service.live_enabled:
        return {"mode": "shadow", "directives": []}
    signals = [service.signals[signal_id]] if signal_id in service.signals else list(service.signals.values()) if signal_id is None else []
    directives_out = []
    account = _account(token)
    balance, risk_fraction, risk_budget, allowed_symbols = _account_risk(account)
    for s in signals:
        if allowed_symbols is not None and s.get("symbol") not in allowed_symbols: continue
        spec = s.get("contract", {})
        lot = lot_size_for_risk(balance, risk_fraction, s["entry"], s["stop_loss"], spec.get("tick_size", 0),
                                spec.get("tick_value", 0), spec.get("volume_min", 0), spec.get("volume_step", 0),
                                risk_budget=risk_budget)
        if s["score"] < 8 or lot <= 0: continue
        directives_out.append({k: s[k] for k in ("signal_id", "symbol", "side", "entry", "stop_loss", "take_profit", "score", "created_at")}
                              | {"lot_size": lot, "status": s["status"]})
    return {"directives": directives_out}

@app.post("/v1/ack", status_code=202)
def acknowledge(body: Ack, authorization: str | None = Header(default=None)):
    _account(authorization.removeprefix("Bearer ") if authorization else None)
    if body.signal_id not in service.signals: raise HTTPException(404, "unknown signal")
    return {"accepted": True, "account_status": body.status}
