# 21 — Provider research graph: parallel tools, a loop and a findings cache

Date: 2026-12-14. Issue #60, PR #100. Previous: [19 — live progress](19-live-progress.md).

## What we built

`POST /research`: a LangGraph graph where **code decides every step** — resolve
the provider on the register, read register facts from SQLite, list the
provider's stored pages (or politely fetch the home page the first time
anyone asks), extract services per page with the existing extraction, assess
in pure code whether the evidence is enough, pick more same-site pages when
it is not, add catalogue price context, cross-check, save findings and
compose a dossier. Fan-out uses `Send` (one `extract_page` per page), the
retry-me loop is a bounded conditional edge (≤2 rounds, ≤6 pages, one token
budget, a `recursion_limit`), and findings land in a cache that serves the
next ask without fetching. The dossier carries facts with verbatim quotes
and four neutral flags — never scores, ranks or recommends.

## Concepts

- **`Send` (map-reduce).** Runs one node once per item when the item count is
  only known at run time; each copy gets its own input and a reducer merges
  the results — like `map { async { … } }.awaitAll()` over a list.
- **A loop with a hard bound.** An ordinary conditional edge that points
  backwards; the state carries a counter and `recursion_limit` is LangGraph's
  own backstop, so the loop must stop.
- **`RetryPolicy`.** Per-node automatic retries for transient failures
  (network timeouts), with the final attempt degrading instead of failing the
  run.
- **Idempotency.** Nodes can run again after a retry or a re-run, so
  `save_findings` is an upsert keyed `(abn, source, kind, value)` — running
  twice leaves the same rows.
- **Fetch on demand, cache the findings.** Instead of crawling 29,574 sites
  up front, a provider's site is fetched the first time someone asks and the
  findings (bounded quotes + URLs only) are cached with a TTL.

## Decisions and why

- **`max_concurrency=1` for the fan-out.** The shared model client owns
  pacing and budget state without a lock (and is shared with `/ask` and
  `/chat`), and the polite fetcher paces one request per second per host —
  parallelism would buy nothing and could corrupt the shared client. `Send`
  still models the per-page shape; ticket 22/24 can revisit when the client
  is thread-safe.
- **Cached path still runs `price_context`.** It is pure code (no fetch, no
  model), so a served-from-cache dossier keeps its price context instead of
  shipping a thinner answer.
- **The evidence gate is the trust boundary.** A website finding exists only
  if its quote is a verbatim span of the stored page text (≤400 chars for the
  cache); a fabricated quote is rejected before the dossier and before the
  cache.
- **Flags, not judgements.** The cross-check emits neutral, exact-worded
  sentences — including one that explicitly says a mismatch is "something to
  ask the provider about, not a finding of wrongdoing".
- **Privacy by construction.** Places known only from the private Maps export
  are never researched and never reach Postgres; page text stays on disk.

## How to say it in an interview

"I built a research agent where deterministic code owns every decision: a
LangGraph graph fans the per-page extraction out with `Send`, loops back
through a pure assessor when a site's home page says nothing — bounded by
rounds, pages, a token budget and a recursion limit — retries only transient
fetch failures, and upserts evidence-grade findings into Postgres so the next
answer for the same provider costs nothing. Every website claim passes a
verbatim-quote evidence gate, and the output is neutral flags over facts,
never a recommendation."

## Check yourself

1. What does `Send` give you that a plain node over a list does not?
2. Why must nodes be idempotent when you add a `RetryPolicy`?
3. Where does the loop's guarantee to stop actually live?
4. Why run the fan-out with `max_concurrency=1` here?
5. What does the findings cache store, and what must it never store?
6. When the model endpoint is down, what does a research run return?
7. Why is `price_context` on the cached path?

**Answers.** 1. Per-item inputs and parallel node copies with a reducer,
when the item count is only known at run time. 2. A retried node re-runs its
writes; only upserts (and pure state merges) keep the rows correct. 3. In the
state's round/page counters, enforced by the conditional edge, with
`recursion_limit` as the backstop. 4. The model client and the polite fetcher
pace shared, un-locked state — one request per host per second anyway.
5. ABN, source, kind, value, quote ≤400 chars, URL, observed date — never
page text, never Maps-only places. 6. Status `researched` with the exact
register facts, a no-website-evidence flag and the limits hit — no error.
7. It is pure code over the catalogue, so a cached dossier keeps its price
context at zero cost.

## Numbers

- 1073 passed / 29 skipped default pytest (+~50 tests); Postgres backend
  1097 passed / 7 skipped; eval gate 15 passed / 4 skipped (~11 min) with
  `research_service_recall: 0.8` enforced; 53 Vitest; zero new dependencies.
- Findings cache: first run 57.2 s → cached run **0.0 s** (0 fetches, 0 model
  calls); quotes capped at 400 chars by code, asserted by contract tests.
- Live: 4 providers (3 stored-page, 1 fetched on demand); `max_rounds`
  limit named in the dossier; retry-degrade dossier with register facts
  intact (token/cost totals pending the daily quota reset — see
  `reports/research.md`).
