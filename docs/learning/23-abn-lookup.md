# 23 — ABN Lookup as a research tool

Date: 2026-12-16. Issue #62, [PR #104](https://github.com/jdhc3m/ndis-provider-navigator/pull/104). Previous: [22 — research inside the chat](22-research-in-chat.md).

## What we built

A third source for the research graph, beside the NDIS register and the provider's
website: the Australian Business Register's ABN Lookup. For a researched provider the
dossier now also records the ABN's status (with its effective date), the entity's
registered name and type, GST registration, and the state and postcode of the main
business location — each with the date it was observed, through the same `Finding`
shape and the same `FindingsCache` and time-to-live as every other source.

The cost of the whole feature is one of each: a **port** (`AbnRegistry` in
`application`, one method), an **adapter** (`adapters/abn_lookup.py` over `httpx`, no
new dependency), a **node** (`abn_lookup`), and an **edge** (one `add_edge` from
`start_research`). Everything else is the bookkeeping a source must have anyway:
findings in `domain`, flags in the cross-check, a `GET /meta` flag, a dossier section.

Two new neutral cross-check flags with fixed wording in `domain`: the ABN is not active
according to the ABR, and the ABR entity name matches neither the business name nor the
legal name on the NDIS register after normalisation — so a name differing only by
"PTY LTD" or case does not flag (the entity-resolution normaliser is reused).

## Concepts

- **Partial failure in a parallel super-step.** `abn_lookup` joins `register_facts` and
  `list_pages` in the same super-step. Its own `RetryPolicy` retries a transient
  failure, and on the final attempt the node degrades to an `abr_unavailable` finding
  instead of raising — the register and website findings merge through the reducer
  untouched. One failing source can never sink the run or the others.
- **Degrading cleanly when a key is absent.** Without `ABN_LOOKUP_GUID` the node makes
  no HTTP request at all and writes one `abr_not_configured` finding; the dossier says
  "the business register lookup is not configured" in plain words and everything else is
  unchanged. An unconfigured optional source is a finding, not an error.
- **Timeouts and retries on an outside service.** A connect/read timeout or a 5xx
  raises `TransientFetchError` (the same exception the page fetcher uses) so the
  framework's `RetryPolicy` can retry it; a malformed body or a 4xx is a typed
  non-retryable `AbnLookupError`; the parser is total — every field read through a
  checked accessor, so a surprise response shape is an exception, never a crash and
  never invented data.
- **A secret that travels one road.** The GUID is read in `config.py` only, sent as a
  query parameter, and never appears in a log, a raised error, a finding or a dossier —
  including the URL httpx logs at INFO, which a logging filter redacts.

## Decisions and why

- **The ABR's degraded kinds are findings, not flags.** `abr_not_configured` and
  `abr_unavailable` are visible in the dossier's business-register section (three plain
  states: facts, not configured, could not be reached), but they never produce a
  cross-check flag — "we could not check" is not "we found something wrong".
- **JSONP envelope parsed, not stripped by regex wishful thinking.** The service
  answers `callback({...})`; the parser strips the wrapper strictly and validates the
  JSON object inside. The live endpoint confirmed the field names before the parser was
  trusted (`Abn`, `AbnStatus`, `EntityName`, `EntityTypeName`, `Gst`, `AddressState`,
  `AddressPostcode`), and a GUID-less probe showed how the service behaves when the
  credentials are wrong: HTTP 200 with empty fields and a `Message` — which is exactly
  why the parser demands a non-empty `Abn` and raises a typed error otherwise.
- **The user agent is the one the project already uses.** The page fetcher's
  identifying `User-Agent` string is reused, not re-invented, so ABR sees the same
  contact identity as every other fetch.
- **One lookup per research run.** The node runs once in the sources super-step and its
  findings join the cache like the others — no scheduled refresh, no bulk lookups, no
  name search (out of scope; resolution stays on the NDIS register).

## How to say it in an interview

"Our research graph runs three independent sources in one parallel super-step: the NDIS
register, the provider's website, and the Australian Business Register. Each carries its
own retry policy, and a source that still fails on its last attempt writes a
'source unavailable' finding instead of raising — so the dossier always contains the
sources that worked. That is the pattern for any tool-augmented agent: partial failure
is a first-class result, not an exception."

## Check yourself

1. What runs in the same super-step as `register_facts` and `list_pages`?
2. Without `ABN_LOOKUP_GUID`, what does the run record, and what HTTP traffic happens?
3. What exception makes the graph retry the ABN Lookup node, and what happens on the
   final attempt?
4. Why does a name differing only by "PTY LTD" not flag, and where does that check live?
5. Where may the GUID appear, and where must it never appear?
6. How do `abr_not_configured` and `abr_unavailable` reach the dossier card, and do they
   ever become cross-check flags?
7. Which normaliser does the ABR name comparison reuse, and from which ticket does it
   date?

### Answers

1. `abn_lookup` — the third source, fanning out from `start_research` and joining at
   `assess`.
2. One `abr_not_configured` finding; no HTTP request is made at all — the node checks
   for the configured port and returns before the adapter exists.
3. `TransientFetchError` (timeout, dropped connection, 5xx) matched by the node's
   `RetryPolicy`; on the final attempt the node returns `abr_unavailable` instead of
   raising, leaving the other sources' findings untouched.
4. The comparison normalises both names through the entity-resolution normaliser before
   comparing, so suffix/case differences vanish; the rule lives in
   `domain/research.py::abr_flags` with the wording pinned by a domain test.
5. In `config.py`, in the query parameter of the request, and nowhere else — not in a
   log record (a logging filter redacts the URL httpx logs at INFO), not in a raised
   error's message, not in a finding, not in an API response (pinned by tests).
6. As findings with source `abr`; the card's "Business register" section renders the
   facts, the not-configured sentence, or the could-not-be-reached sentence — and they
   produce no cross-check flag.
7. `normalise_name` from `domain/entity_resolution.py`, introduced by ticket 03's
   entity-resolution work.

## Numbers

- Default gate: 1152 passed / 40 skipped (was 1121 / 33 after ticket 22), coverage gate
  green; web: 65 Vitest tests (was 62), bundle 277 kB (82 kB gzip).
- Eval gate: 17 passed / 3 skipped (~17 min), every floor unchanged.
- Cost of the tool: 1 port, 1 adapter (167 lines), 1 node, 1 edge, 6 finding kinds,
  2 cross-check flags, 1 `GET /meta` boolean; zero new dependencies.
- ABR endpoint round-trip observed without a GUID: 0.13–0.18 s; the live check with the
  owner's GUID (three golden-set providers, latency in `reports/research.md`) is
  pending the `ABN_LOOKUP_GUID` configuration.
