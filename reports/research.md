# Research live runs (ticket 21)

Date: 2026-12-14. Machine: the LLM-capable Mac; real register DB, real private
pages, real Postgres findings cache (local `pgvector/pgvector:pg16` container).

Runs via `scripts/research_provider.py` (streamed steps) and a metrics
collector that folds the graph state and sums the `Step` token/cost fields.

## Runs

| Provider | ABN | Pages | Outcome | Wall |
|---|---|---|---|---|
| Adapt Housing | 26616783325 | 4 stored, 2 loop rounds | `researched`; register facts + `no website evidence` flag | 345 s |
| Advance Care Solutions | 46394227593 | 3 stored | `researched`; 10 register findings | 65 s |
| Plan Partners - Queensland | 54609868993 | 3 stored | `researched`; register facts; extractions failed (see below), `max_rounds` named | 59 s |
| Sarah Thomas - OT (no stored pages) | 46643038959 | **live home-page fetch** (page_meta gained a `live` row) | `researched`; `max_rounds` limit named in the dossier; register facts returned | 101 s |

Live-behaviour proofs captured on the way:

- On-demand fetching: the no-stored-pages provider's site was fetched through
  the polite fetcher the first time anyone asked, stored under
  `data/private/pages/`, and served from there afterwards.
- Degrading: with the model endpoint unavailable, every extraction failed
  after the client's own 4 attempts (`page failed` steps) and the run still
  ended `researched` with the exact register facts, the
  no-website-evidence flag, and the `max_rounds` limit named — no 500, no
  hung lock.
- Findings cache (Postgres, `ndis_chat.research_findings`): first run with
  `CHAT_DATABASE_URL` set saved findings (`saved 10`); the immediate second
  run was served entirely from the cache — **57.2 s → 0.0 s wall, 0 fetches,
  0 model calls**. `refresh` bypasses (proven on the fresh run above).

## Tokens and cost: pending the quota reset

The daily free-tier quota was exhausted just before these runs (the
compat surface answers 404 with the native surface 200 — the known signature
in `docs/harness/STATE.md`; both `gemini-3.5-flash` and `-flash-lite`
affected). Every extraction therefore ended in the client's retry-degrade
path, which records no usage: `model_calls=0`, tokens 0, cost $0.00 are the
failure-path numbers, not real extraction usage. Per-run tokens and cost at
list price for a fully successful extraction run will be appended here after
the daily quota resets; the eval gate already proves the recall floor
(`research_service_recall: 0.8`, 15 passed / 4 skipped) by replaying the
recorded extraction cache with no model call.

## The business register (ABR) source, ticket 23

The ABR JSON endpoint (`https://abr.business.gov.au/json/AbnDetails.aspx`)
was probed live from this machine on 2026-12-16, without the owner's
`ABN_LOOKUP_GUID` (it is not yet configured in `~/.config/ndis/.env`, so no
real lookup could be made):

- The response shape is exactly the one the adapter parses: a JSONP
  `callback({...})` envelope whose fields are `Abn`, `AbnStatus`,
  `AbnStatusEffectiveFrom`, `Acn`, `AddressDate`, `AddressPostcode`,
  `AddressState`, `BusinessName`, `EntityName`, `EntityTypeCode`,
  `EntityTypeName`, `Gst` and `Message`. Every field the adapter reads is
  present with that exact name.
- Without a GUID the service answers HTTP 200 with empty fields and
  `Message: "The GUID entered is not recognised as a Registered Party"` —
  so a real lookup could not be confirmed yet.
- Round-trip latency to the endpoint over three requests: 0.13 s, 0.16 s,
  0.18 s.

Still pending the owner's `ABN_LOOKUP_GUID`: one real lookup per three
providers of the research golden set, the observed latency of those calls
recorded here, and the adapter's field values confirmed against real
responses (the field *names* are confirmed above).
