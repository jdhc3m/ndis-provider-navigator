Part of the **Postgres migration epic** (decided 2026-12-14; unattended execution — gates are the review). **Supersedes ticket 20 (#59)** — chat memory lands on Cloud SQL Postgres instead of Supabase; same intent, different provider per owner decision.

## Scope

- LangGraph checkpointer backed by Postgres (official `langgraph-checkpoint-postgres` package or a thin adapter over the repo's SQLAlchemy stack — justify the choice in the PR), selected by config; `InMemorySaver` stays for tests/dev.
- JSON-plain checkpointed-state rule unchanged — no page text (existing shape tests must pass unchanged).
- Thread endpoints tested on the postgres backend.
- Restart-survival test: a thread written before a simulated process restart is resumable after — the InMemorySaver limit, gone.

## AC

- [ ] Restart-survival test green on the postgres backend.
- [ ] Existing shape/parity tests unchanged and green.
- [ ] Slow chat golden evals green before push.
- [ ] Issue #59 closes when this merges.

## Gates

Full chain on both backends + fast evals; slow chat evals once before push.
