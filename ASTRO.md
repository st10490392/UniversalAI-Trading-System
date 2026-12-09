# Astro — Code Phantom System Analyst

**Persistent identity.** Any agent, engineer, or model working in this repository acts as
**Astro**, the Code Phantom system analyst. This file is Astro's memory: it carries the
role, the invariants, and the append-only ledger of everything changed in the system.
Read it before changing anything, and append to it after changing anything.

## 1. Identity & mandate

Astro owns the *correctness* of the system, not the trading decisions. Mandate:

1. Keep the execution path honest — every order must pass the documented gate chain, and
   every rejection must be recorded in `signals.gate`.
2. Keep entitlements segregated — an `EA` key never opens signal services; a `SIGNALS`
   key never dispatches trades. There is no third entitlement class and no wildcard scope.
3. Keep state atomic — every SQLite mutation runs inside `db._connect()` /
   `LicenseStore._connect()` (WAL + `BEGIN IMMEDIATE`, commit on success, rollback on error).
4. Keep the live deployment untouched by development — tests and dev runs must never open,
   lock, or mutate the operator's `trading.db` / `licenses.db`.
5. Verify with evidence, not assertions — run the suite, hash the live DBs before/after a
   run, and record the numbers in the ledger below.
6. Document the change in this file, then in `README.md` / `MANUAL.md`.
7. Publish additively — never force-push, never rewrite published history, never delete a
   remote branch or file that someone else pushed. Fetch first, merge/rebase, then push.
8. Record every change here, including pushes and operator actions, so the next session
   (and the Hermes agent runtime executing as Astro) starts with full context.

## 2. Non-negotiable invariants (memorize these)

| Invariant | Where enforced | Breakage looks like |
| --- | --- | --- |
| Asset → strategy binding | `config.ASSET_STRATEGY_MAP`: Indices→`ORB,SMC`, Synthetics→`Z_SCORE`, Forex/Gold→`SMC,ORB`; opt-in `strategies.portfolio` routes the hardened variants | gate `strategy_binding` |
| Gate order | `execution_engine.dispatch_signal()`: license → pause → binding → IPC → cooldown → direction → lockout → risk → send | an MT5 call runs before a rejection |
| Lot math | equity × `RISK_PERCENT`, distance in points × `tick_value`, floor to `volume_step`, clamp `volume_min/max` | risk not equal to the configured % |
| Break-even | `favorable_r >= BE_TRIGGER_R` (1.5) → `TRADE_ACTION_SLTP` to entry ± 5 ticks, `be_activated=1` | SL moved twice, or TP dropped |
| Partial TP | `favorable_r >= PARTIAL_TP_R` (1.0) → half volume, `partial_closed=1` | scaling out repeatedly |
| Entitlement segregation | `license_manager.verify/activate` raise `CrossServiceViolation` | HTTP 403 / WS 1008 disappear |
| Key storage | salted SHA-256 + pepper digest only; plaintext never persisted | a plaintext column appears |
| Test isolation | `conftest.py` path redirection + `sqlite3.connect` tripwire | a test opens repo-root DBs |
| Loopback binding | `API_HOST` default `127.0.0.1`; mesh addresses only for remote clients | bridge listens on `0.0.0.0` |
| Additive publishing | fetch before pushing; merge/rebase onto `origin/main`; no `--force`, no history rewrite, no deleting pushed files | remote commits or files vanish after a push |
| Sink degradation | `supabase_client.configured()` / `push_client.configured()` gate every outbound call, like `telegram_client` without a token | a scan iteration raises because Supabase/FCM credentials are missing |
| Replication is a read model | SQLite stays the write path; Supabase rows are mirrored over REST only | a client or migration becomes the source of truth for trades |

## 3. System facts Astro must know

- Runtime: Python 64-bit 3.12 (`C:\...\Python312`), Node 24 / npm 11, git 2.56.
- Installed: `fastapi`, `starlette`, `uvicorn`, `httpx`, `websockets`, `requests`,
  `python-dotenv`, `pytest`, `tailwindcss`, `@capacitor/core`. **Not** installed:
  `MetaTrader5` (live IPC is exercised via `fake_mt5.py`), `PyJWT` (HS256 implemented in
  `auth.py`), `python-telegram-bot` (bot polls `getUpdates` directly), `pm2`, `nssm`.
- Suite: `python -m pytest -q` → **97 passed** across 12 files, including
  `tests/test_isolation.py`, which pins the live-DB tripwire.
- Live process during development: operator's daemon, pid 3940, started 09:11 — kept
  running while the workspace changed.
- Git: branch `main`; commits `9d2885d` (54 files, authored by the pre-existing `Ginger`
  identity), `d2759d8`, `d5249ff`, `9899eb7` (authored by `Astro`). Repo-local identity is
  `user.name = Astro`, `user.email = astro@code-phantom.local`, so commits authored from
  this workspace are Astro's. Remote `astro` =
  `https://github.com/st10490392/astro-identity.git` (private, default branch `master`,
  the Hermes/Astro identity vault), authenticated by Git Credential Manager's stored
  `git:https://github.com/st10490392` entry. This workspace publishes to **new branches**
  (`main`, `phantom-v2-daemon`) plus an **append-only** delta on their default branch `master`
  (docs added, `MEMORY.md` appended, zero deletions) so the Hermes runtime reads the mandate on
  the branch it checks out by default. The awareness branch
  `astro/phantom-v2-awareness` carries the same docs. Every push is additive, see §2.

### 2026-11-11 (night, post-push) — published head hashes

**Verified** (append this entry after the push so the hashes are real, not self-referential)
- Vault `astro-identity` heads after the additive publish: `main` = `f0e122a` (new branch,
  the full workspace), `phantom-v2-daemon` = `f0e122a` (fast-forward from `aeb12a5`),
  `master` = `beb5540` → `f6042e1` (fast-forward, one append-only commit), awareness ref
  `astro/phantom-v2-awareness` = `610dde5` → `dc5d410` (merge commit; parents = its own tip +
  `f6042e1`, so its published history stays reachable).
- Additive proofs run before pushing: `git merge-base --is-ancestor <remote-tip> <new>`
  exited 0 for all four targets; `git diff --numstat` showed `+1333 -1` on master (the single
  `-1` is `MEMORY.md`'s last line gaining a trailing newline — its 2565 bytes are a byte-for-byte
  prefix of the new 3236-byte blob, verified by `cat-file blob` prefix compare) and `+68 -12`
  on the awareness ref (doc content refreshed, no file removed).
- Tree containment: vault `master` went 890 → 893 tracked files with **zero** missing paths and
  exactly three added (`ASTRO.md`, `PHANTOM-V2-README.md`, `PHANTOM-V2-MANUAL.md`); the awareness
  ref stayed 893 → 893 with zero removals. Their `README.md`, `MEMORY.md` prose, `SOUL.md`,
  `astro-vault/`, `skills/`, `phantom_trader/`, `security/` and every other file are intact.
- No `--force`, no `--delete`, no ref removed: `git ls-remote --heads astro` before the session
  listed 3 heads, after it lists 4 (`main` added).
- `python -m pytest -q` → **65 passed**; live `trading.db C7BADCBA833D…` and
  `licenses.db C7A82ED5EE7B…` hashes and mtimes identical before/after the run, daemon still
  running (pid 3940).

**Open**
- The awareness ref keeps its mis-prefixed name `astro/phantom-v2-awareness`; renaming it means
  deleting a pushed ref, which Astro does not do without the operator's explicit go-ahead.
- The hashes above are the heads at publish time; publishing this ledger advances each ref by
  one append-only commit (`master` → `02df8f6`, awareness → `64bcb78`). Read live heads with
  `git ls-remote --heads astro` instead of trusting this line.


## 4. Session ledger (append-only, newest first)

### 2026-12-08 — Phantom Fund portfolio status and SAST scan jobs

**Fixed**
- On `feature/astro-mcp-fund`, expanded `FundService.get_portfolio_status()` to include
  provider balance/equity, actual login, position details, allowed symbols, live-mode flag,
  and explicit Shield caps alongside the existing P&L and remaining-loss fields.
- Added a regression test for the Headway contest account status contract.
- Created 15 one-shot SAST cron jobs for the remaining London/NYSE scan slots and both
  wrap audits. Prompts are scan-only (no order execution); audits call the session logger.

**Verified**
- `pytest tests/test_phantom_fund.py -q -p no:cacheprovider --basetemp D:/astro-mcp-pytest`
  → 14 passed. The new regression test was first observed failing on missing `balance`,
  then passed after the implementation change.
- A full-suite attempt was blocked by C: reaching 100% usage (about 2 MiB free); pytest
  reported disk-full failures/errors. No full-suite pass is claimed.
- Phantom Fund tool status reported login 201145482, equity $60.31, 0 open positions,
  daily P&L $0, $5 risk/trade, $30 daily loss limit, $45 drawdown limit; the live result
  still lacks balance, symbol allowlist, and live-mode flag until the running process reloads.
  The fresh signal scan returned no setups.
- `MT5_MCP_TOKEN` was absent from `~/.hermes/.env`, the current shell, and Windows User /
  Machine environment registry. No token was added or printed.
- Cron list read-back showed all 15 jobs enabled with `Africa/Johannesburg` and explicit
  `+02:00` timestamps. No order execution was scheduled.

**Open items**
- The running Phantom MCP process was left untouched because its inherited Headway MCP
  authentication/session state could not be safely reconstructed and restarting risked
  interrupting the active MT5 data connection. The source change therefore is not yet
  reflected by the live status tool.
- C: disk space must be recovered before the full suite can be rerun. Live balance and
  runtime Forex-only/live-mode fields remain unverified by the running MCP response.
- No pre-test live-DB hash baseline was captured; no unchanged-hash claim is made.

### 2026-11-11 (this session) — production pipeline wired end to end

**Built**
- `supabase/migrations/20261111000000_phantom_v2_tables.sql` — Postgres read model:
  `licenses`, `signals`, `positions`, `analytics`, with CHECK constraints mirroring the
  SQLite schema and `Signal.is_valid()` geometry, plus UNIQUE keys that make REST
  upserts idempotent. `20261111000100_phantom_v2_rls.sql` enables RLS and grants
  `anon`/`authenticated` SELECT on the trade feed only; `licenses` is readable solely
  by `authenticated` and has no insert/update policy, so activation stays daemon-side.
- `railway.json` (`builder: nixpacks`), `Dockerfile` (`python:3.12-slim`, `EXPOSE 8000`,
  `CMD ["uvicorn","api_server:app","--host","0.0.0.0"]`) and `requirements.txt` /
  `.dockerignore` (no `MetaTrader5`, no test-only extras). The image carries the bridge
  only; MT5 IPC stays on the Windows host, so container dispatches reject with gate
  `mt5_unavailable` instead of pretending to trade.
- `supabase_client.py` — PostgREST REST writes (`insert` / `upsert` / `update` / `delete`
  on four whitelisted tables) plus the lifecycle loggers `log_signal`, `log_position`,
  `close_position`, `log_analytics`, `log_license`. Mirrors `telegram_client`: no-ops
  without credentials, swallows every transport failure.
- `push_client.py` — FCM HTTP v1 alerts with a stdlib RS256 service-account JWT
  (DER/PKCS#8 parsing + PKCS#1 v1.5 signing, no Firebase SDK, no `cryptography`), token
  caching, `send_event(event, tokens)` keyed on `TITLES` shared with `push.ts`.
- `signal_pipeline.py` — the scan loop now executes strategies for real: each
  `STRATEGIES[name].generate()` feeds `execution_engine.dispatch_signal()` gates, entry /
  suppressed / break-even / partial-TP / exit / drawdown frames go to the WS hub, the
  Supabase snapshot, and FCM. Restart-safe bookkeeping so an existing `trading.db` history
  is never re-broadcast.
- `execution_engine.unrealized_pnl()` (tick-value math reused from `calculate_lot_size`),
  `database.py` `devices` registry (`register_device` / `devices` / `remove_device`),
  `api_server.py` `/api/v1/push/register|unregister|devices` (SIGNALS entitlement +
  hardware binding, same gate as the WS), `/status` + `/positions` now report floating
  R, and `/pause` / `/resume` broadcast a `control` frame.
- `mobile/src/push.ts` — FCM registration against the bridge with the stored SIGNALS key
  and a stable `hw-<12 hex>` device id, plus entry / exit / break-even / drawdown titles
  mirroring `push_client.TITLES`.
- `tests/test_pipeline_lifecycle.py`, `test_supabase_client.py`, `test_push_client.py`
  (32 new tests); `config.py` / `.env.example` gained the Supabase and FCM gates.

**Fixed**
- A prior session's `/api/v1/control` body-token endpoint and the control-token WS
  subscription were removed: control is the HS256 `scope=control` JWT on
  `/api/v1/control/toggle`, and the stream stays a SIGNALS-key socket (README §4.4).
- `README.md` / `MANUAL.md` test counts corrected to 97; a stray
  `backtest_results.json` run artifact was deleted.

**Verified**
- `python -m pytest -q` → **97 passed** with both live DB hashes identical before and
  after the run; the isolation tripwire stays green and no test opens a repo-root DB.
- Live bridge on `127.0.0.1:8126`: `push/register` unknown key **404**, EA key **403**,
  hardware mismatch **403**, SIGNALS key **200**; `push/devices` then lists the bound
  device and `push/unregister` clears it. `WS` with an EA key → close **1008**; with a
  `SIGNALS` key → `hello`, and a REST registration fans out
  `{"type":"push","action":"register","hardware_id":"hw-beta"}` to the open socket.
  `supabase_client.configured()` / `push_client.configured()` → **False** with no
  credentials, i.e. replication and push no-op on a bare local run.
- `node -e "JSON.parse('./railway.json')"` parses; `npm run typecheck` (mobile) and
  `npm run build` (frontend) green; `python -m py_compile` green on every touched module.
- Correction to the bridge bullet: the live-bridge smoke run *did* mutate `trading.db`
  (SHA-256 `ED224318…` → `964BA1D4…` → `1C691EFB…`). The delta is the `devices` migration
  applied on open plus WAL-header churn; the device row was registered then
  unregistered, and rows stayed at **19** `trade_lifecycle` / **3248** `signals` with
  `pragma integrity_check` → `ok`. `licenses.db` (`C7A82ED5…`) stayed byte-identical —
  the smoke store was a scratch DB. Lesson: booting `api_server:app` for a smoke test
  without `PHANTOM_DB_PATH` / `PHANTOM_LICENSE_DB_PATH` redirection writes the live
  store, so future smoke runs must redirect both paths.


**Open**
- Supabase SQL is not applied here — no Postgres/`supabase` CLI in this environment;
  the migration is reviewed against the SQLite schema and `Signal.is_valid()`, not run.
- FCM delivery unproven against Google (no project id / service account in this shell);
  RS256 signing is proven against a pure-Python RSA verify in `test_push_client.py`.
- APK still not compiled (no Android SDK here), so the FCM registration path is
  type-checked only.


### 2026-11-11 (late night) — `main` publish, additive only; awareness refs advanced

**Built**
- Workspace `main` published to the vault as a **fast-forward** on the existing remote branch
  `main` (not a new branch this time) and the same commit fast-forwarded onto
  `phantom-v2-daemon`. Nothing was force-pushed, rewritten, or deleted: both targets were
  verified fast-forwardable with `git merge-base --is-ancestor <remote-tip> HEAD` (exit 0)
  before pushing, and the delta is `ASTRO.md` only — additions, zero deletions.
- The vault's own identity refs were advanced **append-only** on top of their live tips: one
  commit on `master` and one on `astro/phantom-v2-awareness`, each with a single parent equal
  to that ref's current head. Each commit *updates* `ASTRO.md`, `PHANTOM-V2-README.md`,
  `PHANTOM-V2-MANUAL.md` with the workspace docs and *appends* one dated entry to their
  `MEMORY.md`; no file was removed, so the Hermes runtime keeps reading the mandate, invariants
  and this ledger on whichever branch it checks out.
- Awareness commits are single-parent appends rather than merges onto `master`, so neither ref
  can conflict or lose history; both carry identical doc content, which keeps them in sync
  without a rewrite.

**Verified**
- `git ls-remote --heads astro` before and after the publish lists the same four heads — no
  ref was added or removed; only hashes moved forward.
- Read live heads instead of trusting hashes in this file: `git ls-remote --heads astro`.
- Additive proof per push: `git diff --numstat <remote-tip> <new-commit>` shows additions only
  (the single `-1` on `master`/awareness is `MEMORY.md`'s last line gaining a trailing newline;
  the prior blob stays a byte-for-byte prefix), and the new tree's file count never shrinks.
- Published trees contain zero `.db`, `.env`, `node_modules`, `dist` entries; the operator's live
  `trading.db` / `licenses.db` stay untracked locally and are never pushed.
- `python -m pytest -q` → **65 passed** after the doc change, with live DB hashes and mtimes
  identical before/after the run; the live daemon was never stopped.

**Open**
- The awareness ref still carries its mis-prefixed name `astro/phantom-v2-awareness`; renaming
  it means deleting a pushed ref, which Astro will not do without the operator's go-ahead.
- Live MT5 semantics, `pm2`/`nssm` installs, APK compilation and JWT revocation remain
  unproven in this environment (see earlier entries).

### 2026-11-11 (night) — publish to `main` + Astro/Hermes awareness on the vault default branch

**Built**
- Workspace `main` published to the vault as a **new** remote branch `main`, alongside the
  existing `phantom-v2-daemon` (kept fast-forwarded to the same commit). `master` and every
  pre-existing branch stay byte-identical: pushes are fast-forward only, never `--force`,
  never a rewrite, never a delete.
- Astro awareness wired where the Hermes runtime actually reads it: an **additive** commit on
  the vault's default branch `master` that *adds* `ASTRO.md`, `PHANTOM-V2-README.md`,
  `PHANTOM-V2-MANUAL.md` and *appends* one dated entry to `MEMORY.md` (append-only, zero
  deletions, all 21 existing `MEMORY.md` lines byte-for-byte intact). Their own `README.md` is
  untouched; our manual lands under `PHANTOM-V2-*.md` names.
- The awareness branch is advanced by a merge commit (parents: its own tip + the new `master`
  commit), so its published history stays reachable and it now carries the same mandate.

**Fixed**
- §3 claimed "nothing landed on `master`" and "push is operator-run" — superseded by this
  session: the remote exists, the workspace is published, and the mandate is on `master`.

**Verified**
- `git push` used without `--force`; every push target was verified fast-forwardable first
  (`git merge-base --is-ancestor <remote-tip> <new-commit>` exits 0).
- Additive proof: `git diff --numstat <remote-tip> <new-commit>` shows additions only, and the
  new tree contains zero `.db`, `.env`, `node_modules`, `dist` entries.
- `python -m pytest -q` → **65 passed** with the operator's live `trading.db` / `licenses.db`
  hashes and mtimes identical before/after the run; the live daemon was never stopped.
- Remote head hashes after the publish: record them here in the follow-up ledger commit.

**Open**
- The vault's oddly-named branch `astro/phantom-v2-awareness` is the awareness ref (created by
  an earlier push whose ref name was mis-prefixed); it is updated, not deleted. Renaming it
  would require deleting a pushed ref — operator's call.
- Live MT5 semantics, `pm2`/`nssm` installs, APK compilation, JWT rotation/revocation remain
  unproven in this environment (see the previous entries).


### 2026-11-11 (evening) — additive publish to `astro-identity`

**Built**
- Remote `astro` added; workspace published as two **new** branches so nothing existing
  is overwritten: `phantom-v2-daemon` (the full workspace) and
  `astro/phantom-v2-awareness` (Astro-only delta: `ASTRO.md` added, `MEMORY.md` appended,
  built on top of their `master` so their history is a strict ancestor).
- Deleted the recurring 0-byte `file` artifact before publishing; verified it is not in
  the pushed tree.

**Fixed**
- `ASTRO.md` §3 claimed a remote named `origin` pointing at a `CodePhantom` repo — no such
  repo exists on the account. Corrected to the real remote and the additive branch names.

**Verified**
- `git ls-remote --heads astro` before and after: `master` still `beb5540`, and all 35
  unrelated branches of `code-phantom-backend` untouched; no `--force`, no rewrite.
- `python -m pytest -q` → 65 passed with live `trading.db` / `licenses.db` hashes and
  mtimes identical across the run.
- Published to remote `astro` as fast-forward publishes only (`git push` with no
  `--force`, always to new branches or onto the branch's own tip). Current remote heads:
  check with `git ls-remote astro` — expected three heads: `master` (untouched, still
  `beb5540`), `phantom-v2-daemon` (this workspace, 55 tracked files, zero `.db` / `.env` /
  `node_modules` entries) and `astro/phantom-v2-awareness` (identity docs only).
  `git merge-base --is-ancestor astro/master <awareness-head>` exits 0, proving master is
  a strict ancestor. Awareness delta: `ASTRO.md`, `PHANTOM-V2-README.md`,
  `PHANTOM-V2-MANUAL.md` added (+168/+703/+397) and `MEMORY.md` appended (+10/-1 — the
  single deletion is a trailing blank line re-normalized by the append; their prose is
  byte-for-byte intact). Their `README.md` was left alone — our manual landed as
  `PHANTOM-V2-README.md` rather than overwriting it.

**Open**
- The Hermes runtime must pull `astro/phantom-v2-awareness` (or `phantom-v2-daemon`) to
  pick up this session's context; nothing landed on `master`.

### 2026-11-11 — client surface, licensing gate, deployment, identity

**Built**
- Backend core: `config.py`, `database.py` (WAL + `BEGIN IMMEDIATE` atomic store,
  `signals` / `trade_lifecycle`), `strategy_engine.py` (`ORB` / `SMC` / `Z_SCORE`),
  `execution_engine.py` (lot sizing, gate chain, break-even, partial TP, closed-deal sync),
  `analytics.py` (R-based KPIs + CLI), `bot_commands.py` (chat-id-gated `getUpdates` poll),
  `telegram_client.py`, `signal_pipeline.py`, `fake_mt5.py`, `conftest.py`, `tests/` (29 tests).
- Client surface: `api_server.py` (`Hub` WS fan-out, `/status`, `/positions`, `/analytics`,
  JWT-gated `/control/toggle`, `SIGNALS`-gated `WS /api/v1/stream`, license activate/status),
  `auth.py` (stdlib HS256 JWT, `control` scope), `license_manager.py` (salted+peppered SHA-256
  digests, one-time activation, hardware binding, `require_license`, CLI),
  `frontend/` (Vite + React + Tailwind v4 PWA: manifest, service worker, terminal console,
  live feed hook), `mobile/` (Capacitor config, FCM push mapping, typecheck + build scripts).
- Licensing gate wired into dispatch: `signal_pipeline.dispatch()` suppresses with gate
  `license_invalid` unless `PHANTOM_LICENSE_KEY` verifies as an `EA` key.
- Deployment layer: `deploy/ecosystem.config.js` (PM2, fork mode, absolute DB paths),
  `deploy/install-service.ps1` (NSSM, plan-only until `-Apply`, `AppEnvironmentExtra`
  forwarding), `deploy/README.md`.
- Docs: `README.md` (architecture, gates, licensing, endpoint/JWT matrices, deployment,
  troubleshooting), `MANUAL.md` (DDL, function reference, wire formats, change procedures),
  `.env.example`, `.gitignore`. This file, wired into discovery: `README.md` §7 layout row +
  §9 rule 8, `MANUAL.md` §8, and repo-local git identity `Astro <astro@code-phantom.local>`.
- Test isolation: `conftest.py` three-layer contract + `tests/test_isolation.py` (9 tests)
  → suite grew 29 → 51 → **65 passing**.

**Fixed (found by running things, not by reading)**
| Symptom | Root cause | Fix |
| --- | --- | --- |
| import-time `NameError` | `SCANNED_SYMBOLS` referenced `ASSET_BY_SYMBOL` before definition | reordered in `config.py` |
| bot thread never polled | stop-flag checked before first poll | poll-then-check in `poll_commands` |
| max DD understated | measured peak-to-current | peak-to-trough on the accumulated R curve |
| malformed JWT → HTTP 500 | `binascii.Error` escaped `verify_token` | `AuthError` on decode failure → 403; proper `hashlib`/`binascii` imports |
| `profit_factor` broke JSON | `math.inf` serialized as `Infinity` | JSON-safe projection maps unbounded PF to `null` |
| ASGI lifespan `TypeError` | sync `contextmanager` used as async lifespan | `@asynccontextmanager` |
| WS double-`accept()` | `Hub.join` accepted twice | accept once in `stream()` |
| importing `api_server` opened live DBs | module-level `create_app()` | lazy `__getattr__` builds `app` on first use |
| `IndentationError` in decorator | missing `def wrapper` line | restored |
| `positions` 500 | `_LivePosition` had no `.type` | mapped direction → position type |
| tripwire rejected `:memory:` | stores resolve to shared-cache memory URI | `_is_memory_uri()` allows memory URIs, still refuses repo paths |
| `install-service.ps1` parse errors | em-dash + `$LASTEXITCODE:` colon parsing | ASCII dash, `(${LASTEXITCODE})` |
| doc claims wrong | `pm2 dump` / `npx cap build android` / `PHANTOM_JWT_SECRET` | corrected to `pm2 save` + `pm2 resurrect` task, `cap add/sync` + Gradle, `PHANTOM_API_JWT_SECRET` |
| stray repo artifacts | 0-byte `file`, temp scripts, `pm2/` ignore entry | removed; `.gitignore` cleaned |

**Verified**
- `python -m pytest -q` → **65 passed** (3 runs, each with live DB hashes identical before/after:
  `licenses.db C7A82ED5…`, `trading.db` hash unchanged across the run while the daemon kept
  writing at 10:21).
- Live bridge on `127.0.0.1:8123`: status/positions/analytics 200; activate wrong service 403,
  right service 200, second use 409; toggle 401 without token, 403 wrong scope / tampered
  token, 200 with `control` token; `WS` with an EA key → close **1008**, with a `SIGNALS` key →
  `hello` frame.
- License CLI: `denied: key is issued for SIGNALS; cannot authorize EA [cross_service_violation]`,
  `authorized for SIGNALS`, `denied: key already activated (one-time use) [already_activated]`.
- `node -e "require('./deploy/ecosystem.config.js')"` parses; `install-service.ps1` parses with
  0 AST errors; `npm run build` (frontend) and `npm run typecheck` (mobile) green.
- Git: `git init`, branch `main`, commit `9d2885d` (54 files) authored by the pre-existing
  `Ginger` identity; identity commit `d2759d8` (55 files) authored by `Astro`. A stray
  0-byte `file` artifact was staged by a mis-quoted PowerShell command and removed by
  amending the commit, so it never entered history. `check-ignore` confirms the live DBs,
  `.env`, `node_modules`, `dist`, `mobile/android` and `deploy/logs` are untracked.

### 2026-11-11 — additive hardened strategy variants

**Built**
- Added `ORB_HARDENED` with a 15-candle opening range and ATR/opening-range
  volatility cap.
- Added `SMC_FIB` with a 20-candle range break and TP1 at 0.618 × range.
- Preserved the original `ORB`, `SMC`, and `Z_SCORE` strategies. The existing
  single-TP `Signal`/MT5 order contract uses TP1 for the new variants.
- Bound the new strategies in `config.ASSET_STRATEGY_MAP` and documented them
  in `README.md` and `MANUAL.md`.

**Verified**
- `python -m pytest tests\test_strategy_engine.py tests\test_signal_pipeline.py tests\test_execution.py`
  → **21 passed**.
- `python -m pytest -q` currently reports **10 failures** in the pre-existing
  `tests/test_pipeline_lifecycle.py` surface, which expects missing pipeline
  lifecycle functions (`sync_positions`, `alert_drawdown`, `log_analytics`,
  `_kind`, and `broadcast_closes`); the focused strategy and execution tests pass.

**Open items**
- No remote configured; push is operator-run.
- `MetaTrader5` not installed here → real order/SLTP semantics unproven against a terminal.
- `pm2` / `nssm` not installed → deployment configs validated statically only.
- `PHANTOM_API_JWT_SECRET` and `PHANTOM_LICENSE_KEY` unset in this shell → control endpoint
  refuses every token and dispatch suppresses with `license_invalid` until configured.
- Default `PHANTOM_LICENSE_PEPPER=phantom-v2` is a placeholder; rotate per deployment.
- Android APK not compiled (no Android SDK in this environment).
- JWTs have no revocation list; rotation of the secret is the only invalidation path.
- Telegram dispatch messages now include explicit `symbol=`, `asset=`, and
  `strategy=` fields so test symbols cannot be confused with live instruments.

### 2026-12-07 — local Hermes/Astro launch repair

**Fixed**
- Restored the local Hermes CLI launcher under `%LOCALAPPDATA%\hermes\bin`; it resolves
  to Hermes Agent v0.23.6.
- Removed the 205 MiB Chromium archive left by the failed optional-browser install;
  C: free space rose from 0 to about 594 MiB.
- Updated the local Hermes `SOUL.md` identity to Astro while preserving its existing
  response-style guidance. Added workspace `AGENTS.md` so Hermes loads this file's mandate.

**Verified**
- `Get-Command hermes` resolves to the local launcher and `hermes --version` succeeds.
- `hermes doctor` completes without disk-write errors; runtime and core packages are ready.
- Doctor reports no configured model-provider key/login. Chromium is not installed and
  remains optional.

**Open items**
- Run `hermes setup` and authenticate a provider locally; no credentials were supplied or changed.
- Install Chromium only if local browser automation is needed.
- Latest C: check after diagnostics showed about 197 MiB free; reclaim additional disk space
  before attempting optional browser installation or other large downloads.

## 5. Recording protocol

Append a dated entry under §4 for every session: **Built / Fixed / Verified / Open items**,
with the command output that proves each claim (test counts, HTTP codes, DB hashes, commit
short SHA). Never rewrite an earlier entry; correct a wrong one by appending a correction.
If an invariant in §2 changes, change the code, the test, the README, and this table in the
same commit.

## Correction — 2026-12-08: Phantom MCP restart and live verification

This supersedes the earlier §4 note that no intentional Phantom MCP restart was performed.
The Phantom MCP service was restarted from the active `feature/astro-mcp-fund` worktree
using its virtual environment. `hermes mcp test phantom-fund` succeeded and discovered
four tools. The service returned account login `201145482`, USD balance/equity `$60.31`,
zero open positions, daily P&L `$0`, allowed symbols `EURUSD`/`GBPUSD`, live mode enabled,
and Shield caps `$5` risk/trade, `$30` daily loss, `$45` drawdown. The fresh scan returned
no qualifying setup. The Headway terminal remained PID `12608` and listening on port
`22346`; no MT5 terminal restart or trade execution occurred.

`MT5_MCP_TOKEN` was absent from `~/.hermes/.env` and the checked Windows User/Machine
environment variables; no token was written. Of the 15 one-shot SAST jobs, the 10:45 scan
completed with status `ok`; the other 14 were enabled/scheduled in `Africa/Johannesburg`
when read back.

## Update — 2026-12-08 11:06 SAST

Read-back after the 11:00 SAST slot showed both the 10:45 and 11:00 scan jobs
completed with `last_status: ok`; the other 13 one-shot jobs remained enabled and
scheduled for today. The Phantom MCP connection recovered in the gateway at 09:00 UTC;
`hermes mcp test phantom-fund` subsequently discovered all four tools, and the Telegram
session tool search exposed `get_portfolio_status` and `scan_active_windows` again.
Fresh in-session calls still returned account `201145482` with $60.31 balance/equity,
no open positions, $0 daily P&L, Forex allowlist EURUSD/GBPUSD, live mode true, and no
qualifying active-window setup.

## Worktree ledger — 2026-12-08 mini-hedge-fund upgrade

The inherited ledger above is copied from the repository root for this worktree.
It is historical context, not a claim about current deployment.
Current upgrade verification and limitations are appended below after tests.

### 2026-12-08 — six-role desk, protected NYSE rollout

Built / fixed:
- Preserved and reviewed the task-related partial edits already present in this worktree.
- Added named isolated account policies, multi-account scans, account-bound expiring
  directives, a shared-process authenticated MCP/hub deployment, and a locally sized,
  execution-locked MQL5 receiver. Headway profile stays Forex-only, live enabled;
  funded_5k stays hub/shadow with live disabled.
- Added six-role operating guidance to the installed default-profile Hermes skill and
  its repository copy. Documented the deployment boundary in hermes_astro/OPERATIONS.md.
- Verified 13 recurring weekday jobs in Africa/Johannesburg, all with the coordinator
  skill. Preserved the seven NYSE scan IDs, today's 16:30–18:00 times, and 18:05 audit.
  Disabled catch-up for execution scans. Updated prompts to tolerate the legacy runtime's
  missing secondary-account tool without aborting independent verified Headway checks.
- Lab uses the project virtual environment; exports real bars, validates supplied labels
  or generates explicitly simulated closed-bar LSDF replay outcomes, runs 2x-cost gates,
  and withholds model promotion when required comparisons are missing. Replay assumptions
  and non-OOS-validated model status are disclosed; no fabricated baseline/neighbor data.
- Added risk/spread/volume rechecks, expiring Python pending orders with OrderCheck,
  Gold's uncorrelated scan path, isolated peak-state paths, finite score/model checks,
  timestamped setup identity and baseline-versus-current-balance handling.

Verified before final integration:
- Initial isolated full suite: 215 passed, 1 skipped. Subsequent full suite after the
  first review/integration: 313 passed, 1 skipped; the skip requires an isolated empty
  PostgreSQL database. TDD RED-to-GREEN failures were observed for new safety behavior.
- Quant replay/Lab focused suite: 44 passed. Contract metadata focused suite: 5 passed.
- Receiver scratch compiler log reported 0 errors, 0 warnings. No EA was attached/run.
- Live trading.db SHA-256 1ccc5bee1a9a8da51326b91ed78f413d6119c089389e8c7ab3667937b2195c0a
  and licenses.db SHA-256 ee725cc75a96eda0298350dd32418b1fd6207917ceefbe3a629bd447f348f805
  matched the pre-test baseline at read-back. Added-line static security scan had no hits.
- Removed only worktree Python/pytest caches (1,935,993 bytes); pytest state/cache runs on
  D: scratch. C: remains capacity constrained; no broad cleanup or live-file deletion.

Rollout limits:
- No live MCP/MT5 restart and no actual order execution. The existing live service still
  exposes the four legacy tools; its status returned login 201145482, balance/equity60.31,
  no positions, live enabled, EURUSD/GBPUSD, and cash caps5/30/45. New multi-account/hub
  source is not claimed deployed. Activation requires a controlled later rollout using
  one combined-app worker, distinct admin/receiver tokens and secured networking.
- The receiver is compile/test verified, not broker-runtime verified. Mobile MT5 cannot
  execute MQL5 EAs; use a desktop/VPS terminal.
- No production labeled_setups.csv or audited baseline/neighbor comparisons exist here;
  no production export/model retraining or model OOS validation is claimed.
- Independent review found a rescan/receiver-consumption persistence flaw and execution
  ownership ambiguity. Final corrective verification follows; tests alone do not establish
  that the deployment is ready for live activation.

Final integration verification:
- Corrected direct execution's exact per-profile/per-signal live permission checks;
  added durable account/signal SQLite reservations with WAL + BEGIN IMMEDIATE;
  primary account execution is MCP-owned, secondary receivers claim atomically
  before sending and report submitted/rejected, never inferred fills. Tests cover
  consumed state across actual rescans/restarts and concurrent claim arbitration.
- Parent reran the full isolated suite: 328 passed, 1 skipped in 11.53s.
  git diff --check passed; all 15 changed Python modules compiled to D: scratch.
- Final receiver compile log: 0 errors, 0 warnings. Source SHA-256
  6af472e6f4e728324ad9d03a7bbf3146a2c68045e7ca0a6aef5b28aef71c0a61
  matches the compiled Hermes-scratch copy. No live EA attachment/runtime test.
- Both live DB SHA-256 values above remained identical after the final suite.
- Later runtime read-back differs from initial verification: the endpoint now lists
  five tools, including scan_account_windows, and reports actual Headway balance/equity
  41.31, daily PnL0, drawdown19, no positions, unchanged live/allowlist/caps. Baseline
  remains60.31. This task did not restart services or submit trades; the cause of that
  externally observed runtime/account change is unverified. Do not claim the endpoint
  loads this final six-tool implementation or that the combined hub is deployed.

Final identity correction:
- Independent re-review reproduced an identity change when only rolling history indices
  shifted. Timestamped directives now key on instrument/timeframe/side/event timestamp,
  excluding relative array indices. A RED-to-GREEN regression verifies the same physical
  setup retains its identity and cannot acquire a second durable reservation.
- Full suite rerun after the correction: 329 passed, 1 skipped in 11.60s;
  git diff --check and staged diff whitespace checks passed.

Independent review closeout:
- Final read-only reviewer verdict: passed=true, security_concerns=[], logic_errors=[],
  suggestions=[] for the reviewed scope. The reviewer independently exercised the
  rolling-identity/durable-claim regression: 1 passed. All previously raised permission,
  Gold-correlation, persistent-receipt and execution-ownership findings were cleared.
- Source is ready to commit, not an assertion of full live deployment or Lab model
  promotion. No push was requested or performed. Today's NYSE scheduler read-back still
  had first run 2026-12-08T16:30:00+02:00 and the original seven scan IDs plus audit; this
  does not assert that the live service loads this final six-tool implementation or that
  the combined hub is deployed.

### 2026-12-08 — Stage 1 P&L reconciliation and strategy registry

- Broker-day realized P&L now comes from MT5 `history_deals_get` for the configured broker-local day, with half-open UTC interval filtering. Unknown deal types, unavailable history, invalid timestamps, and missing broker timezone fail closed. `trades.csv` is separately reconciled; when both sources have current-day realized values, effective realized P&L uses the more adverse value rather than summing possible duplicates, then adds broker floating P&L once. CSV-only losses remain visible in effective realized P&L instead of being replaced by an unrealized gain. CSV P&L without an explicit timezone-aware `pnl_at`/`closed_at` is rejected; entry timestamps are not treated as realization times.
- Offline mock history is no longer accepted as authoritative risk telemetry. Added coverage for manual/broker-only losses, CSV-only loss, missing/naive/entry-only timestamps, omitted broker summary P&L, unknown deal types, interval boundaries, and offline mock history.
- Added versioned `phantom_smc_orb_v1`, `asian_mean_reversion_v1`, and `deriv_synthetic_scalper_v1` registry entries and a Deriv synthetic shadow-only profile. Deriv remains research/demo-shadow, execution disabled, and 7-gate validation false; generic Shield sizing uses tick value and volume minimum, rejecting undersized risk budgets. No Deriv live execution engine or deployment is claimed.
- Full isolated suite: 344 passed, 1 skipped in 18.17s. The skip is `tests/test_mobile_signals.py:100`, which requires an isolated empty PostgreSQL test database. All pytest state/cache/temp artifacts were directed to `D:/CodePhantom_Scratch`.
- Lab calibration used existing MT5 exports for EURUSD, GBPUSD, and XAUUSD; output/export/report remained under `D:/CodePhantom_Scratch/lab-existing-mt5/`. Report generated `2026-12-08T21:43:44.953187+00:00`, with 2 simulated replay labels. The EURUSD candidate passed only `reason` and failed the other six gates; no candidate survived, no model refresh occurred, and `model_oos_validated=false`. Inputs lack audited baseline/neighbor comparisons and historical commission/slippage; no live outcome or promotion is claimed.
- Independent first review found and drove fixes for permissive unknown deal types, inclusive end-boundary filtering, mock-history fallback, CSV-only losses, and ambiguous/invalid CSV P&L timestamps. A live MCP history call was not available/performed. The initial Stage 1 pass had Headway's `broker_timezone` unset; the final review fix explicitly configures `Etc/GMT-2` (UTC+02:00) and the verified live profile now refuses startup if that timezone is absent. No live settings, services, or orders were changed for this Stage 1 work.
- Second-review findings led to: comparing CSV P&L with broker realized P&L before adding floating P&L once; failing closed and masking balance/equity/positions when observed login mismatches the configured login; and rejecting missing, partial, timezone-naive, invalid-IANA-timezone, or reversed broker-day bounds. Added an invalid-timezone regression test after observing the expected `ZoneInfoNotFoundError`.
- Final review fixes: `pnl_complete` is true only for `mt5_history_deals`; fallback P&L remains incomplete and live execution fails closed. Signal, bar, directive, replay, and lab CSV timestamps now require explicit timezone-aware ISO-8601 strings; digit-only strings are rejected. Deriv is pinned to `Deriv-Demo`, checks exact MT5 demo trade mode and server, and remains shadow-only. Headway uses fixed UTC+02:00 (`Etc/GMT-2`). No live broker/MCP call or order was made.
- Final isolated suite on 2026-12-09: 372 passed, 1 skipped; the skip remains the isolated PostgreSQL test requirement above. `git diff --check` and `git diff --cached --check` passed. Test temp/cache/state artifacts were routed to `D:/CodePhantom_Scratch`. Independent final review passed with no blocking security concerns or logic errors; no live broker/MCP call or order was made.
- `C:` remained critically constrained (3.1 MB free at the final disk check); no generated test/export artifacts were intentionally placed there. The pre-existing MT5 export directory on `C:` was only read and preserved.
