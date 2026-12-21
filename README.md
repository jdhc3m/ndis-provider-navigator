# NDIS Provider Navigator

Answers plain-language questions about NDIS providers and pricing over the real NDIS
Commission provider register: a question is parsed into a structured intent and executed
deterministically — register filters as SQL, price limits as a pure lookup in the official
support catalogue (by support item number, or by a service name such as "occupational
therapy" or "OT" mapped to catalogue items in code), pricing-rule questions answered only
with citations that are verbatim spans of the Pricing Arrangements document — and it
refuses rather than guess. Where the model is used to read a provider's website, every
service claim ships with the verbatim quote from that page and the register's own caveat
that it does not record profession.
Python 3.12, FastAPI, Pydantic v2, SQLAlchemy 2, uv; the front end (`web/`, ticket 09) is
React 19 + TypeScript strict + Vite + Tailwind v4 with pnpm.

## Architecture

```mermaid
flowchart TD
    Web["web/ — React + TypeScript single page<br/>HTTP only; typed client generated from the OpenAPI schema"]
    API["adapters/api — FastAPI<br/>/providers · /price-limits · /support-items<br/>/ask · /ask-rule · /chat · /meta"]

    subgraph L["src/ndis — enforced inward: domain ← application ← adapters/api"]
        APP["application — use cases over ports:<br/>Ask (intent → deterministic sections → output guard)<br/>AskRule (retrieve → judge → citation check)<br/>ListProviders (filter → rank by distance → page)<br/>GetPriceLimit · SearchSupportItems · extraction use cases"]
        DOM["domain — pure code, no frameworks:<br/>intent schema (total parser) · answer output guard<br/>citation span check · chunking · price_limit()<br/>service-name search (pinned alias table)<br/>haversine + postcode centroids · extraction confidence floor"]
        ADP["adapters — SQLite repositories · sqlite-vec / pgvector rule store<br/>OpenAI-compatible LLM client · caches · Langfuse tracing (optional)"]
    end

    DB[("data/ndis.db<br/>providers · outlets · support items<br/>provider_links · page_meta · postcode_centroids")]
    IDX[("rule index: data/rule_index.db (sqlite-vec)<br/>or a Postgres rule_chunks table (pgvector)<br/>fixed + heading chunks")]
    PRIV[("data/private/<br/>embedding, extraction and page caches<br/>never committed")]

    Web -->|"POST /ask"| API --> APP
    APP --> DOM
    APP --> ADP
    ADP --> DB
    ADP --> IDX
    ADP --> PRIV
```

Five call sites go to the model — everything else is deterministic code:

| # | Call site | Where | Deterministic check behind it |
| --- | --- | --- | --- |
| 1 | Intent parse (question → JSON intent) | `POST /ask`, `POST /chat` | Total parser in `domain/intent.py`: an invalid part is dropped whole; `domain/answer.py`'s output guard re-checks the composed answer |
| 2 | Service extraction (provider website → service claims) | `scripts/extract_services.py` (cache, then served by `/ask` and `/chat`) | Confidence floor `MIN_SERVED_CONFIDENCE` in `domain/extraction.py`; every quote re-verified verbatim against the stored page at answer time |
| 3 | Rule judge (chunks → grounded answer or refusal) | `POST /ask-rule`, and the rule part of `POST /ask` and `POST /chat` | Similarity threshold refusal; every citation checked in `domain/pricing.py` to be a verbatim span of a retrieved chunk from the cited page |
| 4 | Embeddings (rule-index build, per-question retrieval) | `scripts/build_rule_index.py`, `AskRule` | Content-hash disk cache; cosine-similarity gate before any judge call |
| 5 | Follow-up rewrite (conversation → standalone question) | `POST /chat`, one call per follow-up turn, none on a first turn | Total parser in `domain/chat.py`: only a non-empty string of at most 500 characters is accepted; anything else falls back to the user's raw message with a machine reason |

Import-linter enforces the layering; `web/` reaches the API only over HTTP. Tracing
(Langfuse) wraps every model call site and is a no-op without keys.

The same ask pipeline also exists as a LangGraph graph (`ticket 15`):
`src/ndis/adapters/graphs/ask_graph.py` wraps the named stages of `application/ask.py`
one node each — the intent parse routes to a pre-execution refusal or fans out to the
provider, price and rule sections, which run in parallel in one super-step and join once
at the service-evidence step before the output guard. `POST /ask` still runs the
straight-line `Ask` use case; the graph is proved equivalent by an eval that replays the
intent cache through both and requires field-for-field identical answers
(`evals/test_ask_graph_parity.py`). Its committed diagram is
[docs/graphs/ask_graph.md](docs/graphs/ask_graph.md) (regenerate with
`uv run python scripts/run_ask_graph.py --diagram`; a test fails on drift), and the
concepts are mapped in [docs/learning/langgraph-map.md](docs/learning/langgraph-map.md).

## Multi-turn conversations

`POST /chat` keeps a conversation: the body is `{"thread_id": string | null, "message"}`
and the answer is `{thread_id, standalone_question, rewritten, rewrite_reason, answer}`
with `answer` in the same shape `POST /ask` returns. A first turn (no `thread_id`) costs
one model call; a follow-up is rewritten into a standalone question from the thread's
recent turns first, so it costs two — and the answer names that standalone question so
you can see how the follow-up was understood. A follow-up that asks for a
recommendation or a funding decision is still refused (`decision_request`), and an
injection attempt inside a follow-up is still contained: history and message are data
in the rewrite prompt, and the existing refusals run downstream of the rewritten
question. `GET /chat/{thread_id}` returns the stored turns so a page can restore a
conversation; a thread holds at most 50 turns.

**A provider-lookup turn runs the research graph inside the conversation (ticket 22):**
"Tell me about &lt;provider&gt;" (or "tell me about the second one" — the rewrite names
the provider and its ABN from the page the previous turn showed) routes to the research
graph as a subgraph and streams its live progress notes into the chat. The answer gains
an optional `dossier` — register facts, verbatim website quotes, catalogue price limits
and neutral flags — and an ambiguous name pauses with a choose-provider question whose
options are the register matches (business name, suburb, state, ABN); the resume
re-enters the subgraph with the chosen ABN. An ABN is accepted only when its digits
appear in the message or a provider shown earlier in the thread carried it — the model
never supplies one from memory — and an invalid option re-asks the same question.

**The chat memory is durable when the app is served from Postgres, and the mode is
visible:** `NDIS_DATABASE_URL` (the Cloud SQL migration, ticket 38) stores every
conversation in the database — threads survive restarts (`GET /meta` reports
`chat_memory: "postgres"`); the empty default keeps conversation memory in the server's
RAM (`chat_memory: "in_memory"`), where restarting the server loses it by design. The
thread id is the only thing a client has to remember, and a lost one simply starts a new
conversation.


## Data sources and licences

| Source | Used for | Licence / credit (checked 2026-11-10) |
| --- | --- | --- |
| [NDIS Commission registered provider CSV](https://www.ndiscommission.gov.au/provider-registration/find-registered-provider/download-csv) | Provider source of record (providers, outlets, registration groups, status) | [CC BY 4.0 Australia](https://www.ndiscommission.gov.au/copyright-and-disclaimer) — "© Commonwealth of Australia" |
| [ABR ABN Lookup web services](https://abr.business.gov.au/Tools/WebServices) (JSON `AbnDetails.aspx`) | Business-register facts for a researched provider: ABN status and its effective date, entity name and type, GST registration, main business location state and postcode | Free web services under the [ABN Lookup Web Services Agreement](https://abr.business.gov.au/Tools/WebServicesAgreement): relevant extracts may be provided "as is" and at your own risk, no Commonwealth endorsement may be implied, and withdrawn details must be deleted on notice. Requires a personal `ABN_LOOKUP_GUID`; unset, the source is skipped and the dossier says so |
| [NDIS Support Catalogue 2026-27 (XLSX)](https://www.ndis.gov.au/providers/pricing-and-payments/pricing/what-support-catalogue) | Price limits, support item numbers, registration groups | NDIA website material under CC Attribution–NonCommercial 3.0 ([NDIA copyright page](https://www.ndis.gov.au/policies-rules-and-legal/using-our-websites-and-social-media/copyright)); attribute the NDIA |
| [NDIS Pricing Arrangements and Price Limits 2025-26 v1.1 (PDF)](https://www.ndis.gov.au/providers/pricing-and-payments/pricing/pricing-arrangements) | The pricing-rule text the RAG index is built from | Same NDIA CC BY-NC 3.0 terms |
| [Australian postcodes CSV](https://github.com/matthewproctor/australianpostcodes) (Matthew Proctor) | Postcode centroids for distance ranking, and the suburb-name gazetteer (the `Delivery Area` rows are the `localities` table behind `GET /providers?locality=` and the /ask suburb questions) | The source repository carries no licence file; the author describes the dataset as free and "regarded as public domain" |
| Google Maps export of Brisbane providers (private) | Local bootstrap only: entity resolution and the page-collection seed | Owner's own export; lives under git-ignored `data/private/`, never committed |

The register is the provider source of record; the register does not record profession, so
services come from the provider's own website and are only ever shown with the quoted
evidence and the caveat sentence. The ABN Lookup facts (ticket 23) come from the Australian
Business Register and are shown as `GET /meta`'s `abn_lookup_configured` allows: with no
`ABN_LOOKUP_GUID` they are simply absent, stated in the dossier, with no request made.
Downloaded source data is never committed — only the fetch scripts are.

Two Python dependencies are worth naming: `pymupdf` (PDF chunking) is dual-licensed
AGPL-3.0 or Artifex commercial — the only AGPL dependency — and `sqlite-vec` (the vector
index) is MIT/Apache-2.0. Both statements come from the installed packages' own metadata.
The rest of the runtime stack (FastAPI, pydantic, SQLAlchemy, uvicorn, httpx, openpyxl,
rapidfuzz, trafilatura, langfuse) is MIT/BSD/Apache.

## Setup

Prerequisites: Python 3.12 with [uv](https://docs.astral.sh/uv/) (CI pins 0.13.7), Node
22 and pnpm (Corepack picks the exact version — if a global pnpm newer than the
`packageManager` pin refuses to run, `corepack prepare pnpm@11.11.0 --activate` once). No
key is needed to install, to run the unit/integration tests, or for the
register/catalogue/postcode bootstrap.

**Environment.** Copy `.env.example` to `~/.config/ndis/.env` and fill in
`LLM_BASE_URL` (a hosted OpenAI-compatible chat endpoint), `LLM_MODEL`, `EMBED_MODEL` and
`LLM_API_KEY`. The config module reads plain environment variables — there is no dotenv
loader — so source it per shell before any key-dependent command:

```sh
set -a; source ~/.config/ndis/.env; set +a
```

Optional: `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY` enable tracing; `RULE_*`,
`NDIS_DB_PATH`, `WEB_DIST_DIR`, `EXTRACTION_DIR`, `PAGES_DIR` override defaults (see
`src/ndis/config.py` and `src/ndis/api/dependencies.py`). `NDIS_DATABASE_URL` (empty
default) moves the served database from the SQLite file to a `postgresql://` URL
(psycopg 3, ticket 36). `NDIS_RULE_INDEX_URL` (empty default) moves the pricing-rule
index from the sqlite-vec file to pgvector in that Postgres database (ticket 37) —
the query-time embedding cache moves into the same database with it, while the
build-time cache stays the local SQLite file. A server deployment (`NDIS_SERVER`,
ticket 40's cutover) reads Postgres only: it refuses to start without
`NDIS_DATABASE_URL`, and the rule index and the query-time embedding cache follow the
served database without `NDIS_RULE_INDEX_URL` — one URL drives every database role
(Secret Manager `ndis-database-url` on the served Cloud Run deployment, ticket 41). `ABN_LOOKUP_GUID` (empty default) adds the
Australian Business Register for a lookup's business-register facts (ticket 23); unset,
that source is skipped and the dossier says so.

**Public data** (downloads land in git-ignored `data/public/`, databases in `data/`).
Measured 2026-11-10 on a fresh clone: register fetch ≈ 4 min, register load ≈ 12 s,
everything else seconds:

```sh
uv sync --locked

uv run python scripts/fetch_public_data.py --only register    # Commission CSV, ~42 MB; browser-UA guarded
uv run python scripts/load_register.py                        # -> data/ndis.db (29,574 providers, 64,734 outlets)
uv run python scripts/fetch_public_data.py --only catalogue   # NDIS Support Catalogue 2026-27
uv run python scripts/load_catalogue.py                       # -> support_items (1,017)
uv run python scripts/fetch_public_data.py --only postcodes   # Matthew Proctor CSV
uv run python scripts/load_postcodes.py                       # -> postcode_centroids (3,173)
```

Every fetch is verified (minimum size, minimum distinct rows) and a bad download is
deleted, not kept. **Key-dependent:** the rule index needs the embedding endpoint —
measured ~5 paced minutes on a fresh clone; the whole corpus is ~135 k input tokens, a
couple of US cents at list prices ([reports/cost.md](reports/cost.md)):

```sh
uv run python scripts/fetch_public_data.py --only pricing_pdf
uv run python scripts/build_rule_index.py                     # ~460 chunks over both strategies
# into Postgres instead (the served NDIS_RULE_INDEX_URL):
# uv run python scripts/build_rule_index.py --index-url postgresql://...
```

**Private data (optional, local-only).** These steps fill in what the public sources
cannot: which Maps places are register providers (exact coordinates for distance), and
what each provider's website says it offers. All of them need the owner's Maps export as
`data/private/maps_brisbane.db` and write only into `data/private/` plus two tables in
`data/ndis.db` (`provider_links`, `page_meta`):

```sh
cp /path/to/maps-export.db data/private/maps_brisbane.db
uv run python scripts/resolve_entities.py                     # -> provider_links (see reports/entity_resolution.md)
uv run python scripts/collect_pages.py                        # polite fetch of provider pages (robots-aware)
uv run python scripts/extract_services.py                     # LLM extraction, cached per provider; key + quota
```

Without these, everything still runs: provider cards carry register facts and distances
only, and service evidence is simply absent (never invented). The full ~300-provider
extraction run has not been done — the measured results below are over ten labelled sites.

**Run:**

```sh
uv run uvicorn ndis.api.app:app --port 8000     # API on :8000; register_snapshot_date from data/public/register.csv
pnpm --dir web install
pnpm --dir web build                            # once, then restart uvicorn — the page is served at /
```

**Serving from Postgres** (the 2026-12-14 cutover; SQLite stays the local/dev default
above): point the app at a `postgresql://` URL with `NDIS_DATABASE_URL` and set
`NDIS_SERVER=1` for a server deployment — the repositories, the pricing-rule index
(pgvector), the query-time embedding cache and the chat checkpoints all follow that one
URL, and startup refuses to run without it. `GET /meta` reports the backend as
`database: "postgres"`. The one-off migration from the SQLite files is
[docs/runbooks/migrate-to-cloud-sql.md](docs/runbooks/migrate-to-cloud-sql.md)
(`scripts/migrate_sqlite_to_postgres.py`); the deployment plan is
[docs/deploy.md](docs/deploy.md):

```sh
set -a; source ~/.config/ndis/.env; set +a
export NDIS_DATABASE_URL=postgresql://user:pass@host:5432/ndis?sslmode=verify-full
export NDIS_SERVER=1
uv run uvicorn ndis.api.app:app --port 8000
```

The page has two tabs: **Chat** (the default) holds a multi-turn conversation — the
browser keeps only the conversation's id, the server keeps the turns, and a reload
restores them from `GET /chat/{thread_id}` (a server restart loses them; the page says
so). **Search** is the single-question page, unchanged, including its `?q=` link
parameter.

Then check, in order: `GET /meta` (configured models and data dates), `GET
/providers?near=4101&max_km=5&limit=5` (ranked by distance), `GET
/providers?locality=South%20Bank&state=QLD` (suburb resolved to postcode 4101 in code;
an unknown or ambiguous suburb is a 422 with the candidates), `GET
/price-limits?item=15_056_0128_1_3&state=QLD` (catalogue limit, no model involved), `GET
/support-items?q=occupational%20therapist` (30 matches, the five base items first, no
model and no key), and `POST /ask` with a question (needs the key; the rule part
degrades to a refusal with reason `no_chunks` until `build_rule_index.py` has run).
`POST /ask` with `"What is the price limit for occupational therapy in Queensland?"`
answers with the catalogue's matching items and their limits — the mapping from a
service name to support items is code, never the model, and the answer marks every row
as coming from the catalogue. `POST /ask` with
`"Which provider is best for my autistic child? Recommend one."` must refuse with reason
`decision_request` — that refusal is the product. Multi-turn: `POST /chat` with
`{"message": "plan managers in Paddington QLD"}` starts a thread, and a second call with
that `thread_id` and `"only the approved ones"` answers the follow-up in context (the
answer names the standalone question it was rewritten into; see
[Multi-turn conversations](#multi-turn-conversations)).

`docs/demo.md` is a five-minute demo script over these endpoints; `docs/recording-checklist.md`
turns it into a 3-minute screen recording.

**Tests and evals:**

```sh
uv run pytest                     # unit + integration + eval tests; LLM mocked; no key, no data
uv run pytest -m eval --no-cov    # the eval gate; replays committed captures, no quota
```

The eval gate enforces the floors in `evals/thresholds.yaml`. Suites that need `data/`
(the register DB, the rule index, the private caches) skip with a visible notice when it
is absent — CI never claims they passed. The gate spends no model quota: it replays
committed captures and disk caches. Model calls made outside the gate (serving, index
build) go through the hosted free tier, which throttles per minute and per day; the
adapter retries and then fails loudly (HTTP 502), never degrades silently. Known wart:
`evals/test_extraction.py` creates an empty `data/ndis.db` as a side effect, which can
un-skip the register-backed suites on a later data-less run (listed under
"Not built yet").

**Development gates** (run before finishing any change; see `AGENTS.md`):

```sh
uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run lint-imports && uv run pytest
uv run python scripts/check_no_stubs.py
uv run python scripts/check_private_data.py --tracked
pnpm --dir web check   # when web/ changed
```

`uv.lock` is resolved against PyPI by CI, which fails when the committed file differs; on
a machine that resolves through a mirror, `git update-index --skip-worktree uv.lock` and
restore the CI artifact (details in `docs/harness/STATE.md`).

## Measured results

Numbers are copied from the reports; each table names its source. Thresholds live in
`evals/thresholds.yaml` and are never lowered to make a run green.

**Service extraction** — per-service macro precision/recall over ten hand-labelled
provider sites, LLM vs the earlier regex baseline (source:
[reports/extraction.md](reports/extraction.md), 2026-11-09 run):

| | LLM | regex baseline |
| --- | --- | --- |
| macro precision | **84%** | 56% |
| macro recall | 90% | 93% |

The baseline is scored on a different corpus (the Maps crawl's slug hits), so its higher
recall partly measures the crawler's reach. Serve time applies the measured
confidence floor (`MIN_SERVED_CONFIDENCE` = 0.75 in `domain/extraction.py`): every claim
below the floor on the labelled set was an expression of interest, not an offered service;
without the floor precision is 73.2% and recall identical.

**Pricing-rule retrieval** — hit@3 over ten golden questions whose cited page was verified
against the PDF (source: [reports/retrieval.md](reports/retrieval.md)):

| chunking strategy | chunks | hit@3 |
| --- | --- | --- |
| fixed 600-token windows | 175 | 10/10 |
| heading-aware | 284 | 10/10 |

Refusal gate: the on-topic floor is top-1 similarity 0.751 (weakest golden question), the
off-topic band tops out at 0.620; the threshold is 0.65, with the judge and the verbatim
citation check behind it.

**Eval gate** (source: `evals/thresholds.yaml` header notes; enforced by `pytest -m eval --no-cov`):

| metric | floor | measured |
| --- | --- | --- |
| filter accuracy (12 golden /ask filter cases, exact match) | 0.85 | 12/12 = 1.0 |
| rule hit@3 | 0.7 | 1.0 (both strategies) |
| extraction macro precision (labelled sites, served claims) | 0.8 | 0.840 |
| refusal recall (5 golden refusal/adversarial cases) | 1.0 | 5/5 = 1.0 |
| service resolution (8 golden /ask service cases with expected items) | 0.85 | 8/8 = 1.0 |

**Latency and cost** (source: [reports/cost.md](reports/cost.md), 2026-11-09 runs through
the free tier of the configured hosted endpoint; dollars are what the measured usage would
cost at published list prices):

| pipeline step | n | p50 s | p95 s |
| --- | --- | --- | --- |
| intent parse (`POST /ask`) | 3 | 1.3 | 1.8 |
| rule judge + answer (`POST /ask-rule`) | 3 | 1.7 | 2.6 |
| question embedding (retrieval gate) | 2 | 0.7 | 2.2 |
| service extraction (per page) | 3 | 1.4 | 1.6 |

Cost over the golden set: intent parse $0.0056, rule-judge calls $0.0478 (measured, 50
calls), extraction over the ten labelled sites $0.0484 (46 page calls), embeddings
$0.0001. The eval gate itself costs nothing at run time — it replays committed captures.
Judge-faithfulness agreement (agent labels vs the model judge on served answers):
7/10 = 0.70, with 10 of 20 template rows still awaiting owner labels — full judge
validation is not done (below).

**Research: fixed workflow vs model-driven agent** — the same ten golden providers, tools
and `compose_dossier` run in both designs: the fixed ticket 21 graph and the opt-in
`RESEARCH_MODE=agent` tool-calling loop (source:
[reports/research_agent.md](reports/research_agent.md), 2026-12-16 run):

| mode | service recall | register facts correct | model calls | tool calls | tokens (in/out) | cost at list price | median s | runs hit a limit |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| fixed | 95.7% | 10/10 | 43 | 0 | 85824/8150 | $0.0461 | 23.8 | 0 |
| agent | 94.7% | 10/10 | 89 | 84 | 135543/6078 | $0.0559 | 44.1 | 5 |

The agent found fewer labelled services at 1.2× the cost and twice the model calls, with
five runs stopped at the step ceiling — the fixed workflow stays the default.

## Not built yet

Honest list; nothing here should be assumed from the demo:

- Region names and other area words — "Gold Coast", "Sunshine Coast", "northside", LGA or
  SA4 names are not understood as locations; only suburb names (the postcode CSV's
  `Delivery Area` localities), postcodes, states and the Brisbane-area flag are.
- ABN Lookup — provider research resolves against the NDIS register snapshot only; an
  ABN that is not on it is "not on register", not looked up at the ABR.
- Model-chosen tools — the intent parse labels the turn (search, price, rule, provider
  lookup) and code picks the branch; the model never chooses which tools to call.
- Provider research limits — one provider per turn, no side-by-side comparison, no
  score or ranking in the dossier, and no dossier export; the dossier is the chat
  card and the `POST /research` reply.
- Typo correction and "did you mean" suggestions — a suburb name is matched on its
  normalised spelling only; a misspelling is reported as unknown rather than guessed.
- Fuzzy vector name match — provider names are matched exactly (domain, normalised name,
  registered-Maps links); no fuzzy/vector name search for "something like".
- Model routing — one configured model serves every step; no cheap/fast routing or
  fallback selection.
- Chat memory on the SQLite dev default — conversations are durable when the app is
  served from Postgres (`chat_memory: "postgres"` in `GET /meta`), but the local/dev
  default keeps every thread in the server's RAM on purpose, so a restart loses them
  there; that is the documented dev-only trade-off.
- Auth and rate limits — the API is unauthenticated and unthrottled; not for deployment.
- PAPL version tracking — the rule index is built from PAPL 2025-26 v1.1; a new release
  means re-fetching and rebuilding by hand (`PRICING_PDF_URL` in
  `scripts/fetch_public_data.py`).
- Full judge validation — 10 of the 20 `evals/judge_verdicts.yaml` rows await owner
  labels; agreement is 0.70 over the agent-labelled ten only.
- Nearest-outlet distance origin — a provider matched via a Brisbane outlet but with an
  interstate head office is measured from the head-office postcode centroid; nearest
  outlet would be better.
- `exact_coordinates()` loads all registered provider links per request (fine at 223, an
  obvious per-request query otherwise).
- `/providers` SQL latency is ~3–9 s/query (register-scale join, pre-existing; `near`
  ranking itself is ≈8 ms over 29,574 providers).
- `evals/test_extraction.py` creates an empty `data/ndis.db` as a side effect, which can
  un-skip the register-backed eval suites on a later data-less run.
- Textarea border contrast 1.23:1 vs WCAG 1.4.11 in the web form.
- The full ~300-provider extraction run is pending (≈ $1.34 at list prices, paced after
  quota resets).

## Learning notes

One note per ticket under `docs/learning/` — decisions, rejected alternatives, numbers:
[start here](docs/learning/LEARNING_LOG.md). Repo/harness state:
[docs/harness/STATE.md](docs/harness/STATE.md).

## Delivery harness

One issue, worktree, branch and squash-merged PR per ticket; CI must be green and an
independent Reviewer agent posts `APPROVE` on the PR before merge (`main` requires the
`quality` and `web` checks). Nothing under `data/private/` is ever committed — the
pre-commit hook blocks staging it and CI checks tracked paths; `git log --all -- data/private`
must stay empty.
