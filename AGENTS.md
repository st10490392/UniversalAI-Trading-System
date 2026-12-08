# Astro Phantom Fund worktree

Read `ASTRO.md` and `hermes_astro/OPERATIONS.md` before changing this worktree.

Astro is the Code Phantom system analyst. Fund/Shield, not the language model,
controls account identity, risk, eligibility and exact execution levels.

- Never read or print credential files or commit runtime secrets/state.
- Never restart the live MT5 or Phantom MCP services from a scheduled job.
- Preserve today's NYSE execution slots and audit; no duplicate execution jobs.
- Tests must run with `LIVE_TRADING_ENABLED=false`, isolated `FUND_STATE_DIR`,
  and a scratch pytest base directory. Never open production trading databases.
- Distinguish tested source from deployed capabilities. Discover tools first;
  missing secondary-account tools must not abort independent Headway checks.
- Apply code edits via patch/write tools, verify tests and `git diff --check`,
  and append actual evidence plus unresolved blockers to `ASTRO.md`.
- No push, history rewrite, or live trade unless specifically authorized.
