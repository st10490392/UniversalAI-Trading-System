"""CodePhantom backend licensing client (license-check.v1).

The Railway backend is the only licensing authority. This module never reads
local licence tables, never trusts a caller-supplied licence status, and never
treats a missing answer as authorization: every failure path returns
"unauthorized" (fail closed) rather than raising into a trading path.

Secrets: the integration key is read from the environment on every call and is
never logged, never cached, never returned. Logs carry instance_id + reason
only, per docs/contracts/license-check.v1.md in the backend repository.
"""
from __future__ import annotations

import logging
import os
import re
import time
from datetime import datetime, timezone
from typing import Any

import requests

log = logging.getLogger("codephantom.licensing")

SCHEMA_VERSION = 1
# The contract fixes the trust window at 300 s; the engine may never extend it.
MAX_CACHE_SECONDS = 300
REASONS: frozenset[str] = frozenset(
    {
        "AUTHORIZED",
        "EA_INSTANCE_NOT_ACTIVE",
        "LICENCE_NOT_FOUND",
        "LICENCE_NOT_ACTIVE",
        "LICENCE_EXPIRED",
        "LICENCE_REVOKED",
        "LICENCE_SUSPENDED",
        "NOT_ENTITLED",
    }
)
MASKED_LOGIN = re.compile(r"^\*{2,}[0-9A-Za-z]{0,4}$")
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
ACCOUNT_KEY = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}")
REASON_CODES: dict[int, str] = {
    400: "REQUEST_REJECTED",
    401: "INTEGRATION_KEY_INVALID",
    403: "REFUSED",
    404: "INSTANCE_NOT_FOUND",
    409: "INSTANCE_AMBIGUOUS",
}
DEFAULT_TIMEOUT_SECONDS = 5.0
UNAUTHORIZED = "UNAUTHORIZED"


class CredentialRetired(Exception):
    """The backend no longer accepts this engine credential (revoked/rotated)."""


def backend_url() -> str:
    return os.getenv("CODEPHANTOM_BACKEND_URL", "").rstrip("/")


def engine_key() -> str:
    return os.getenv("CP_ENGINE_KEY", "")


def enabled() -> bool:
    """Authorization is mandatory. Unconfigured = every account unauthorized."""
    return bool(backend_url()) and bool(engine_key())


def cache_seconds() -> int:
    raw = os.getenv("LICENSE_CHECK_FRESHNESS_SECONDS", str(MAX_CACHE_SECONDS))
    try:
        value = int(raw)
    except ValueError:
        return MAX_CACHE_SECONDS
    return max(1, min(MAX_CACHE_SECONDS, value))


def timeout_seconds() -> float:
    raw = os.getenv("LICENSE_CHECK_TIMEOUT_SECONDS", str(DEFAULT_TIMEOUT_SECONDS))
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_TIMEOUT_SECONDS
    return max(0.5, min(15.0, value))


class Answer(dict[str, Any]):
    """A validated license-check.v1 answer. Never contains credentials."""

    @property
    def authorized(self) -> bool:
        return self.get("authorized") is True and self.get("reason") == "AUTHORIZED"

    @property
    def paper_permitted(self) -> bool:
        return (self.authorized and self.get("paper_trading_permitted") is True
                and self.get("account_type") == "DEMO" and self.get("mode") == "PAPER"
                and self.get("connectivity") == "ONLINE")

    @property
    def live_permitted(self) -> bool:
        # Contract invariant: live execution is never granted by this answer.
        return self.authorized and self.get("live_trading_permitted") is True


def _instant(raw: Any) -> datetime | None:
    if not isinstance(raw, str):
        return None
    try:
        value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value


def _answer(body: Any) -> tuple[Answer, float] | None:
    """Strict validation. Anything unexpected means: no answer, fail closed."""
    if not isinstance(body, dict):
        return None
    data = body.get("data")
    if not isinstance(data, dict):
        return None
    allowed = {
        "schema_version", "checked_at", "fresh_until", "authorized", "reason", "instance_id",
        "account_type", "mode", "connectivity", "licence_status", "expires_at", "entitlements",
        "ea_entitled", "paper_trading_permitted", "live_trading_permitted",
    }
    if set(data) - allowed or data.get("schema_version") != SCHEMA_VERSION:
        return None
    if not UUID.fullmatch(str(data.get("instance_id") or "")):
        return None
    reason = data.get("reason")
    if reason not in REASONS:
        return None
    authorized = data.get("authorized")
    if not isinstance(authorized, bool) or authorized is not (reason == "AUTHORIZED"):
        return None
    if not isinstance(data.get("ea_entitled"), bool) or not isinstance(data.get("paper_trading_permitted"), bool):
        return None
    if data.get("live_trading_permitted") is not False:
        return None  # a backend claiming live permission is not this contract
    entitlements = data.get("entitlements")
    if not isinstance(entitlements, list) or not all(isinstance(v, str) for v in entitlements):
        return None
    if data.get("account_type") not in {"DEMO", "REAL", "UNKNOWN"}:
        return None
    expires_at = data.get("expires_at")
    if expires_at is not None and _instant(expires_at) is None:
        return None
    checked_at, fresh_until = _instant(data.get("checked_at")), _instant(data.get("fresh_until"))
    if checked_at is None or fresh_until is None or fresh_until <= checked_at:
        return None
    window = (fresh_until - checked_at).total_seconds()
    if window > MAX_CACHE_SECONDS:
        return None  # a longer trust window than the contract allows is rejected
    return Answer(data), min(window, cache_seconds())


def _selector(instance_id: str | None, account: dict[str, str] | None) -> dict[str, Any] | None:
    if instance_id is not None:
        if not UUID.fullmatch(instance_id):
            return None
        return {"schema_version": SCHEMA_VERSION, "instance_id": instance_id}
    if account is not None:
        login = account.get("login_masked", "")
        server = account.get("server")
        if not MASKED_LOGIN.fullmatch(login) or (server is not None and not 1 <= len(server) <= 120):
            return None
        body: dict[str, Any] = {"schema_version": SCHEMA_VERSION, "account": {"login_masked": login}}
        if server:
            body["account"]["server"] = server
        return body
    return None


def _post(url: str, headers: dict[str, str], body: dict[str, Any], timeout: float) -> tuple[int, Any]:
    response = requests.post(url, headers=headers, json=body, timeout=timeout)
    try:
        return response.status_code, response.json()
    except ValueError:
        return response.status_code, None
class LicenseClient:
    """Per-instance authorization cache. A failed answer is never trusted."""

    def __init__(self, post: Any = _post) -> None:
        self._post = post
        self._cache: dict[str, tuple[Answer, float]] = {}
        self._credential_retired = False

    @staticmethod
    def _key(instance_id: str | None, account: dict[str, str] | None) -> str | None:
        """A cached answer is only ever reused for the exact same binding."""
        if instance_id:
            return "instance:" + instance_id
        if account:
            return "account:" + account.get("login_masked", "") + "|" + account.get("server", "")
        return None

    @staticmethod
    def _refused(instance_id: str | None) -> Answer:
        return Answer({"authorized": False, "reason": UNAUTHORIZED, "instance_id": instance_id or ""})

    def check(self, *, instance_id: str | None = None, account: dict[str, str] | None = None,
              refresh: bool = False) -> Answer:
        selector = _selector(instance_id, account)
        key = self._key(instance_id, account)
        if selector is None or key is None:
            self._note(instance_id, UNAUTHORIZED, reason_code="INVALID_SELECTOR")
            return self._refused(instance_id)
        if not enabled():
            self._note(instance_id, UNAUTHORIZED, reason_code="BACKEND_NOT_CONFIGURED")
            return self._refused(instance_id)
        if self._credential_retired:
            # A retired credential means every cached answer is untrusted.
            self._cache.clear()
            self._note(instance_id, UNAUTHORIZED, reason_code="INTEGRATION_KEY_INVALID")
            return self._refused(instance_id)

        if refresh:
            self._cache.pop(key, None)
        cached = None if refresh else self._cache.get(key)
        if cached and cached[1] > time.time():
            return Answer(cached[0])

        now = time.time()
        try:
            status, body = self._post(
                backend_url() + "/api/v1/integrations/license/check",
                {"X-CP-Integration-Key": engine_key(), "Accept": "application/json"},
                selector,
                timeout_seconds(),
            )
        except (requests.RequestException, OSError, CredentialRetired):
            # No answer at all. Never treated as authorization.
            self._cache.pop(key, None)
            self._note(instance_id, UNAUTHORIZED, reason_code="TRANSPORT_FAILURE")
            return self._refused(instance_id)

        error = body.get("error") if isinstance(body, dict) else None
        code = error.get("code") if isinstance(error, dict) else None
        if status == 401:
            if code in {"INTEGRATION_KEY_INVALID", "INTEGRATION_KEY_REQUIRED"}:
                self._credential_retired = True
                self._cache.clear()
            self._note(instance_id, UNAUTHORIZED, reason_code=code or "INTEGRATION_KEY_INVALID")
            return self._refused(instance_id)
        if status in (400, 404, 409):
            self._cache.pop(key, None)
            self._note(instance_id, UNAUTHORIZED, reason_code=REASON_CODES.get(status, "BACKEND_REFUSED"))
            return self._refused(instance_id)
        if status == 403:
            parsed = _answer(body)
            if parsed is None:
                self._cache.pop(key, None)
                self._note(instance_id, UNAUTHORIZED, reason_code="MALFORMED_RESPONSE")
                return self._refused(instance_id)
            answer, _window = parsed
            if answer.authorized or (instance_id and answer.get("instance_id") != instance_id):
                return self._refused(instance_id)
            # An untrusted answer is never cached.
            self._cache.pop(key, None)
            self._note(instance_id, str(answer.get("reason") or UNAUTHORIZED))
            return Answer(dict(answer))
        if status != 200:
            self._cache.pop(key, None)
            self._note(instance_id, UNAUTHORIZED, reason_code=REASON_CODES.get(status, "BACKEND_REFUSED"))
            return self._refused(instance_id)

        parsed = _answer(body)
        if parsed is None:
            self._note(instance_id, UNAUTHORIZED, reason_code="MALFORMED_RESPONSE")
            return self._refused(instance_id)
        answer, window = parsed
        if instance_id and answer.get("instance_id") != instance_id:
            # The answer describes a different instance: never reuse it.
            self._note(instance_id, UNAUTHORIZED, reason_code="INSTANCE_MISMATCH")
            return self._refused(instance_id)
        deadline = min(now + window, _instant(answer["fresh_until"]).timestamp())
        if answer.get("expires_at"):
            deadline = min(deadline, _instant(answer["expires_at"]).timestamp())
        received = datetime.now(timezone.utc)
        if answer.authorized and (deadline <= received.timestamp() or _instant(answer["checked_at"]) > received):
            return self._refused(instance_id)
        self._cache[key] = (Answer(dict(answer)), deadline)
        self._note(instance_id, str(answer.get("reason")))
        return Answer(dict(answer))

    def invalidate(self, instance_id: str | None = None) -> None:
        """Drop cached trust: after a revoke, or whenever a binding changes."""
        if instance_id:
            self._cache.pop("instance:" + instance_id, None)
        else:
            self._cache.clear()


    def retired_credential(self) -> bool:
        return self._credential_retired

    @staticmethod
    def _note(instance_id: str | None, reason: str, *, reason_code: str | None = None) -> None:
        # Never log the credential, the request body or the answer body.
        target = instance_id or "account-selector"
        if reason_code:
            log.warning("license check unresolved (instance=%s, code=%s)", target, reason_code)
        else:
            log.info("license check (instance=%s): %s", target, reason)


client = LicenseClient()


def check_account(account: str, cfg: dict[str, Any] | None = None) -> Answer:
    """Authorize one engine account from the backend's binding.

    The backend's instance id is the identity. An account without one cannot be
    authorized, so it stays monitoring-only instead of falling back to a local
    licence record.
    """
    if not ACCOUNT_KEY.fullmatch(account or ""):
        return Answer({"authorized": False, "reason": UNAUTHORIZED, "instance_id": ""})
    instance_id = (cfg or {}).get("backend_instance_id")
    if isinstance(instance_id, str) and UUID.fullmatch(instance_id):
        return client.check(instance_id=instance_id)
    return Answer({"authorized": False, "reason": "INSTANCE_NOT_BOUND", "instance_id": ""})


def trading_permitted(account: str, cfg: dict[str, Any] | None = None, *, live: bool = False) -> tuple[bool, str]:
    """(may_open_new_positions, reason). Live execution is never granted here."""
    if live:
        return False, "LIVE_EXECUTION_NOT_PERMITTED_BY_CONTRACT"
    answer = check_account(account, cfg)
    return answer.paper_permitted, str(answer.get("reason") or UNAUTHORIZED)


def authorization_required(account: str, cfg: dict[str, Any] | None = None) -> tuple[bool, str]:
    """Monitoring is always allowed; only new entries need this answer."""
    answer = check_account(account, cfg)
    return answer.authorized, str(answer.get("reason") or UNAUTHORIZED)

