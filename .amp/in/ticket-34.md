Part of the **Postgres migration epic** (decided 2026-12-14 with the owner). Execution is unattended: deterministic gates are the review. Hybrid loop per `docs/harness/STATE.md` — gates + parity jobs run on Actions, the agent implements one ticket per trigger, and a red gate stops the conveyor. Cutover strategy: dual adapter behind the existing ports, flip in the final ticket. Target: **Cloud SQL for PostgreSQL 16 with pgvector**.

This ticket builds the conveyor before anything rides on it.

## Scope

- New CI `hygiene` job: PR title and commits must follow Conventional Commits; branch name must match `ticket/NN-slug`. Fails the PR otherwise.
- Harness loop uses `gh pr merge --auto --squash` so a green `quality` job merges without human action; branch protection already requires `quality`.
- Update `docs/harness/STATE.md` (and the harness prompt notes) with the conveyor contract: one ticket per branch, gates green → auto-merge → next ticket starts.

## Out of scope

- Postgres service-container job (arrives with the dialect-neutral ticket).

## AC

- [ ] `hygiene` job green on this PR and demonstrably blocking on a deliberately non-conventional PR title (probe).
- [ ] Auto-merge demonstrated on this PR (merges with no human click).
- [ ] Docs updated; no app code change.

## Gates

Full chain: ruff, ruff format, mypy, lint-imports, pytest with coverage.
