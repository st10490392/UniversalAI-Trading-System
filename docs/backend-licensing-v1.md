# Backend licensing (license-check.v1) and the EA credential transition

Status: **implemented in this repository; backend side implemented and tested in
`code-phantom-backend` (`docs/contracts/license-check.v1.md`)**. The Railway backend
is the sole licensing authority. Nothing in this repository decides whether a
customer is licensed.

## What changed here

| Mechanism | Before | Now |
|---|---|---|
| `brain.py` EA poll authorization | local `licenses` SQLite rows via `X-License-Key` | backend answer per bound instance; no mapping = `UNAUTHORIZED` (monitor-only) |
| `brain.py` admin licence create/toggle/reset-device | issued/revoked local `UAI-*` keys | retired (`410 Gone`); `GET /api/admin/licenses` stays as a read-only history view |
| `account_licenses.py` issue/revoke/reset | issued `uai_*` tokens with scopes | retired (`410 Gone`); historic rows remain for notification routing |
| `paper_control.py` trading authorization | `Bearer uai_*` could authorize entry | new exposure requires `backend_licensing`; `uai_*` tokens authenticate notification/dashboard transport only |
| `internal_ea.py` | gateway digest or `uai_*` licence | gateway digest (transport) + backend authorization (permission); unbound instance = monitoring only |
| `control_storage.py` | licence state store | unchanged as history; no authorization path reads it |

`ADMIN_PIN` remains a **dashboard-owner transport check** (read-only admin views);
it authorizes nothing that trades.

## Client contract (see backend `docs/contracts/license-check.v1.md`)

`POST {CODEPHANTOM_BACKEND_URL}/api/v1/integrations/license/check`
with `X-CP-Integration-Key` (an `ENGINE_GATEWAY` credential, scope `license.check`).
Request: `{"schema_version":1,"instance_id":<uuid>}` (preferred) or the masked-login
selector. Response: `{data:{authorized, reason, fresh_until, paper_trading_permitted,
live_trading_permitted:false, ...}}`.

Implementation: `backend_licensing.py`.

Environment (never hardcoded, never logged):
- `CODEPHANTOM_BACKEND_URL` — backend base URL (required; unconfigured = every account unauthorized)
- `CP_ENGINE_KEY` — the engine gateway credential (issued by the backend owner at
  `POST /api/v1/admin/platform/integrations {kind:"ENGINE_GATEWAY"}`)
- `EA_INSTANCE_IDS_JSON` — interim `{"<mt5_login>": "<ea_instances uuid>"}` mapping until
  the EA bridge below replaces it
- `LICENSE_CHECK_FRESHNESS_SECONDS` (default 300, clamped to the contract maximum) and
  `LICENSE_CHECK_TIMEOUT_SECONDS` (default 5 s)

Guarantees enforced by `backend_licensing.LicenseClient`:
- cache keyed by exact binding (instance id or masked login+server), never reused across bindings;
- trust window capped at 300 s, refreshed before it lapses;
- every failure path (timeout, connection error, 400/401/404/409/5xx, malformed body,
  over-long freshness window, live-permission claim, instance mismatch) returns
  "unauthorized", never an exception into a trading path;
- a `401 INTEGRATION_KEY_INVALID` marks the credential retired and clears every cached answer;
- monitoring, quote ingestion, position management and emergency flatten never consult
  the answer — only NEW entries do, so an unauthorized account manages and closes its
  open positions instead of opening anything (`execution-plan` returns `enabled:false`,
  `authorization:"REFUSED:<reason>"`, empty entry list).

## Binding re-sync (existing engine accounts)

`POST /internal/ea/provision` for an account that already exists updates **only**
the persisted `backend_instance_id` in `ea_gateway.config`: MT5 identity, control/feed
digests, risk caps and every other config key stay untouched, and no duplicate engine
account is created. An omitted `backend_instance_id` keeps the stored binding (there is
no separate validated unbind operation), a malformed UUID is refused before any write,
and an id another engine account already holds is refused - one backend instance serves
exactly one engine account, so a rebinding cannot point at another customer's instance.
Cached authorization for the previous instance is dropped on a successful change, so the
new instance id is checked fresh; a change that cannot be persisted drops the cached
trust too, leaving the account fail closed.

## EA credential transition (required, not yet wired end-to-end)

`UniversalAI_EA.mq5` today sends `X-License-Key: <UAI-* key>` to
`GET {ServerURL}/api/ea/poll/{account}/{symbol}` (MT5 `WebRequest`). That header is now
ignored by `brain.py` for authorization; the poll is authorized from the backend via the
account's instance mapping. The target identity is the backend's EA-instance credential:

1. Owner/staff creates the customer's `ea_accounts` row and the customer calls
   `POST /api/v1/me/ea-instances {label, ea_account_id}` (needs the `ea.monitoring`
   entitlement and the `ea.remote_monitoring` flag). The response returns a one-time
   `cpk_*` instance key bound to exactly one `ea_instances` row.
2. The EA replaces `LicenseKey` input with `InstanceKey` and sends
   `X-CP-Integration-Key` on `POST /api/v1/integrations/ea/register` and
   `/api/v1/integrations/ea/heartbeat` (backend `docs/contracts/ea-bridge.v1.md`).
   The heartbeat response returns the bound `instance_id`, which replaces
   `EA_INSTANCE_IDS_JSON` as this repository's mapping source.
3. Revocation is symmetric: backend revoke of the instance or credential makes the next
   heartbeat 403 `EA_INSTANCE_DISABLED` and the next license-check
   `EA_INSTANCE_NOT_ACTIVE`; the EA keeps monitoring and manages open positions only.

Exact gaps to close before the bridge is live (do not invent endpoints):
- backend flags `ea.remote_monitoring` / `ea.remote_commands` are off until compliance review;
- the EA-side client repository (`code-phantom-ea/platform_bridge`) is not present on this machine;
- `configure_bridge.py` (uncommitted user work) still targets `brain.py` loopback polling; it must gain
  the backend base URL + instance key once the bridge exists.

No live trading is enabled by this change: `live_trading_permitted` is hard-coded `false`
by the contract and `backend_licensing.trading_permitted(live=True)` always refuses.
