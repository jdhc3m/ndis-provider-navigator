# ndis-provider-navigator

Python 3.12, uv, FastAPI, Pydantic v2, SQLAlchemy 2. Run Python with `uv run`. Front end (ticket 09): `web/` (React 19, TypeScript strict, Vite, Tailwind v4, pnpm); run with `pnpm --dir web <script>`.

Layers (enforced by import-linter): domain -> application -> adapters/api. `web/` talks to `api` over HTTP only, through the client generated from the OpenAPI schema. `domain` imports nothing from frameworks; `application` imports only `domain`. New external dependency: justify it in the PR body.

Before you finish any change run: `uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run lint-imports && uv run pytest`. Evals: `uv run pytest -m eval --no-cov` (the coverage gate applies to the unit/integration run only). The default `uv run pytest` deselects the `slow` marker (the register-backed `evals/test_ask_golden.py` and `evals/test_ask_graph_parity.py`); run the full eval gate once before pushing — CI enforces it again. If `web/` changed: `pnpm --dir web check` (typecheck, lint, format, test, build).

Never commit anything under `data/private/`. Never put model/vendor names outside `config.py` and env (the front end reads them from `GET /meta`). UI design decisions follow `web/design-system/MASTER.md`, generated with the `ui-ux-pro-max` skill. Never make an LLM output trusted without a deterministic check in `domain`.

Tests: pytest, fixtures in `tests/conftest.py`, LLM calls mocked via the `LLMClient` port; integration tests use a temp database via the backend-selected `engine` fixture. Evals live in `evals/` and are marked `@pytest.mark.eval`; the register-backed ones are also `slow` (deselected by the default run).

Database backends (ticket 36): repositories are dialect-neutral SQLAlchemy; SQLite stays the default. `NDIS_DATABASE_URL` (empty default) serves the app from a `postgresql://` URL with psycopg 3 instead of `NDIS_DB_PATH`. Tests select the backend with `NDIS_TEST_DB_BACKEND=sqlite|postgres` (default sqlite; postgres targets `NDIS_TEST_POSTGRES_URL`, default `postgresql://postgres:postgres@localhost:5432/postgres`, database `ndis_test` created per run). CI runs a required `postgres` job — the full gate chain against a `pgvector/pgvector:pg16` service. The pricing-rule index has both adapters behind the same port (ticket 37): `NDIS_RULE_INDEX_URL` (empty default) serves it from pgvector in that database (query-time embedding cache included), the empty default keeps the sqlite-vec file; both adapters must pass the shared port contract tests (`tests/test_rule_store_contract.py`). Chat memory follows the same database (ticket 38): with `NDIS_DATABASE_URL` set the LangGraph checkpointer is the official Postgres saver (`adapters/pg_chat_checkpointer.py`) and threads survive restarts; the empty default keeps the in-memory saver (tests/dev) whose restart loss is by design. Cutover (ticket 40): a server deployment sets `NDIS_SERVER=1` and then requires `NDIS_DATABASE_URL` — startup fails fast without it — and the rule index plus the query-time embedding cache follow the served database (`NDIS_RULE_INDEX_URL` still overrides a split setup). Deployment is all-Google since ticket 41: Cloud Run runs the repo `Dockerfile` (listens on `PORT`), the file artifacts (`REGISTER_CSV_PATH`, `EXTRACTION_DIR`, `PAGES_DIR`) live on a read-only GCS mount, and the database credentials are Secret Manager secrets. The SQLite paths remain the documented local/dev fallback.

Commits: Conventional Commits. One ticket per branch `ticket/NN-slug`.

Token discipline (measured: screenshots + whole-file reads dominated tool context):
- Never Read image files (`.png`/`.jpg`), including `docs/screenshots/` — they are for humans. Verify a screenshot exists with `ls -la` and `sips -g pixelWidth`; never view it.
- `read` with `offset`/`limit` slices; `grep` first to locate, then read only the matching region. No multi-file `cat` one-liners.
- Keep bash output small: prefer `-q`, `| tail -20`, targeted diffs (`git diff -- file`) over full `git diff origin/main...HEAD`.
- Inner test loop: `uv run pytest -x -q --no-cov -k <affected>`; run the full gate chain once at the end.
- Subagents: prefer several short runs (one per stage) over one long run; report findings, not raw file dumps.

LangGraph (tickets 15–24): graphs live only in `src/ndis/adapters/graphs/`. A node is a thin wrapper around an `application` use case or stage function; no business rule lives in a graph module. Model calls go through the `LlmClient` port, never a LangChain model class. State that is checkpointed holds JSON-plain values and never page text. After changing a graph, regenerate its diagram in `docs/graphs/`; a test fails on drift.
