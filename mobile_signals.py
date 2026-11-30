"""Staging server-to-server projection. No engine or execution dependencies."""
import hmac
import json
import math
import os
import re
import time

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from control_storage import read_mobile_engine
import engine_registry

router = APIRouter()
SYMBOLS = ("XAUUSD", "Germany 40")
DIRECTIONS = ("BULLISH", "BEARISH", "NEUTRAL")
NO_STORE = {"Cache-Control": "no-store"}


def fail(status):
    raise HTTPException(status, "Mobile signals unavailable", headers=NO_STORE)


def number(value):
    return type(value) in (float, int) and 0 <= value <= 1e15 and math.isfinite(value)


def project(state, now):
    config = state["config"]
    if (config.get("paper_mode") is not True or config.get("mode") != "paper"
            or config.get("execution_mode") != "signal_only"
            or ("registration" in state and state["registration"].get("enabled") is not False)):
        fail(503)
    bias = []
    for symbol in SYMBOLS:
        item = state.get("bias", {}).get(symbol, {})
        stamp = item.get("as_of")
        stale = not number(stamp) or not 0 <= now - stamp <= 300
        direction = item.get("direction")
        row = {"symbol": symbol, "stale": stale, "direction": "NEUTRAL"}
        if not stale and direction in DIRECTIONS:
            row["direction"] = direction
            ai = item.get("ai")
            # Free-form model output may contain private context. Project only a
            # validated score and a closed-vocabulary assessment.
            if isinstance(ai, dict) and ai.get("available") is True and ai.get("decision") in ("APPROVE", "VETO"):
                score = ai.get("confidence")
                if number(score) and score <= 1:
                    row["ai"] = {"decision": ai["decision"], "confidence": score}
        bias.append(row)
    alerts = []
    for alert in state.get("alerts", [])[-50:]:
        if (isinstance(alert, dict) and alert.get("symbol") in SYMBOLS
                and alert.get("side") in ("BUY", "SELL")
                and all(number(alert.get(k)) and alert[k] > 0 for k in ("entry", "stop", "target", "opened_at"))):
            alerts.append({k: alert[k] for k in ("symbol", "side", "entry", "stop", "target", "opened_at")})
    return {"bias": bias, "alerts": alerts}


async def verified_lab(request: Request):
    account = os.getenv("MOBILE_SIGNALS_ACCOUNT", "")
    secret = os.getenv("MOBILE_SIGNALS_SECRET", "")
    if (os.getenv("APP_ENV") not in ("staging", "production")
            or not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,63}", account)
            or not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", secret)):
        fail(503)
    # Reject reuse of other server credentials, including dynamically named
    # account tokens regardless of their variable names. The internal
    # server-to-server secret may serve both the projection and the EA gateway.
    if any(v == secret for k, v in os.environ.items()
           if k not in ("MOBILE_SIGNALS_SECRET", "EA_GATEWAY_SECRET")):
        fail(503)
    try:
        registry = json.loads(os.environ.get("PAPER_ACCOUNTS_JSON", "{}"))
        if any(cfg.get(role) == "MOBILE_SIGNALS_SECRET" for cfg in registry.values()
               for role in ("control_token_env", "feed_token_env")):
            fail(503)
        digests = [v.get("control_digest") for v in engine_registry.provisioned().values()] + \
                  [v.get("feed_digest") for v in engine_registry.provisioned().values()]
        if engine_registry.digest(secret) in digests:
            fail(503)
    except (AttributeError, ValueError):
        fail(503)
    if not hmac.compare_digest(request.headers.get("authorization", "").encode(), ("Bearer " + secret).encode()):
        fail(401)
    if request.query_params:
        fail(400)
    async for chunk in request.stream():
        if chunk:
            fail(400)
    return account


@router.get("/internal/mobile/signals", include_in_schema=False)
def mobile_signals(account: str = Depends(verified_lab)):
    try:
        raw = read_mobile_engine(account)
        if raw is None:
            fail(404)
        payload = project(json.loads(raw), time.time())
    except HTTPException:
        raise
    except Exception:
        fail(503)
    response = JSONResponse(payload, headers=NO_STORE)
    if len(response.body) > 32768:
        fail(503)
    return response
