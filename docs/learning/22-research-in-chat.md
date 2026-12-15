# 22 — Research inside the chat: routing, subgraph and the dossier card

Date: 2026-12-15. Issue #61, [PR #102](https://github.com/jdhc3m/ndis-provider-navigator/pull/102). Previous: [21 — provider research graph](21-research-graph.md).

## What we built

A `provider_lookup` turn in the chat: the intent gains
`provider_lookup {name, abn}`, and a conditional edge in the chat graph routes such a
turn to the **research graph of ticket 21, embedded as a subgraph** — a search, price or
rule turn never enters it, and a lookup turn runs no search section. The model only
labels the turn; code picks the branch. Three things make the turn safe and alive:

- **Grounding guards in `domain`**: an ABN is accepted only when those 11 digits appear
  in the question text or belong to a provider the conversation already showed; a name
  only when it appears in the (rewritten) question. Anything else the model returns is
  invented and nothing is researched. `/ask` refuses a lookup-only question with its own
  machine reason (`provider_lookup_unsupported`) — provider facts are the chat's and
  `POST /research`'s business.
- **The pause inside the subgraph.** An ambiguous name interrupts *inside* the research
  graph with a choose-provider question (options: business name, suburb, state, ABN);
  the interrupt bubbles out of the parent node and the run pauses on the conversation's
  own checkpoint. A resume re-enters the node, the subgraph runs again from its start,
  the deterministic register read returns the same candidates, and the resume value
  arrives at the same `interrupt()` call — so the run continues inside the subgraph with
  the chosen ABN. An invalid option loops back (`reask`) and the next pause carries the
  reason, exactly like the ticket 18 locality loop.
- **Live progress and the dossier card.** Every research node emits one custom
  `progress` event (counts and URLs only), the subgraph's steps reach the stream with
  their own namespace, and the chat answer gains the `dossier` (register facts, verbatim
  website quotes, catalogue price limits, neutral flags) which the page renders as a
  card — with a "Tell me about this provider" action on every search-result card and a
  Refresh button that re-runs with `refresh: true`.

## Concepts

- **Routing with a conditional edge.** The intent is a label the model produced and the
  parser verified; the graph's conditional edge maps that label to exactly one branch.
  One prompt change adds a branch without touching the graph's wiring logic — the same
  shape as a `when` over a sealed command.
- **A subgraph that pauses and resumes inside a parent.** LangGraph propagates a child
  `interrupt()` to the parent; the parent's checkpoint (under the conversation's thread)
  carries the pause. On resume the parent node re-runs, and the child re-runs from its
  start — everything before the interrupt must be deterministic and idempotent (here: a
  register read), because it executes again.
- **`checkpointer=False` on a subgraph, on purpose.** The research state carries stored
  page text and raw HTML; the page-text rule (ticket 16) forbids checkpointing it. The
  subgraph therefore never saves state — the *parent's* checkpoint is the only saved
  state a paused research turn leaves behind, and the resume value still reaches the
  inner `interrupt()` (verified against the installed langgraph 1.2.24 with a throwaway
  parent/child pair before any wiring).
- **Guarding an identifier the model returns.** The parse keeps the lookup only when it
  is grounded in what the user actually typed or was shown; the guard lives in the
  domain, takes the question text plus the thread's shown ABNs, and fails safe — an
  invented ABN is a rejection reason and an empty intent, never a research run.
- **Custom progress events from deep inside a run.** `get_stream_writer()` inside
  subgraph nodes surfaces as `custom` chunks with the subgraph's namespace when the
  parent streams with `subgraphs=True`; the mapping layer (ticket 19) forwards the
  message strings only, so page text never leaves the process even though the chunks
  themselves carry it.

## Decisions and why

- **The interrupt lives inside the research subgraph, not at the chat level.** The
  issue's design says so, and it keeps the choose-provider loop where the candidates
  are: the re-ask reason is derived inside the same run that consumed the previous
  resume, so every pause after the first carries it without extra chat state. The
  alternative (ticket 18's two-phase pause at the parent) would work too but would
  split the research flow across two nodes for no benefit here.
- **The research subgraph is compiled `checkpointer=False`.** Its state is not
  JSON-plain (dates, domain objects) and carries page text; checkpointing it would
  break the standing rule and the Postgres saver's serde. The pause works through the
  parent's checkpoint alone — proven by the restart test that pauses, throws the saver
  and graph away, rebuilds both over the same Postgres database and resumes to a
  dossier.
- **An empty `{name: null, abn: null}` lookup is no lookup at all.** The lite model
  echoes the shape's nulls for every non-lookup question; treating that as a rejection
  turned every empty intent into a lookup error (caught by the /ask golden refusal
  floor, 2/6 below 1.0). Dropped silently — a refusal must say why it refused in the
  user's vocabulary, not the schema's.
- **The rewrite prompt names the provider and its ABN for positional references.** The
  turn summaries already carry `providers_shown` in order; the rewrite ("tell me about
  the second one") materialises name + ABN, which satisfies the ABN guard through the
  question text itself — the thread-context whitelist is the belt to that braces.
- **`POST /ask` refuses a lookup-only question** (`provider_lookup_unsupported`) instead
  of executing nothing: the honest answer names where the feature lives, and the ask
  pipeline gains no research section.

## How to say it in an interview

"We added a tool branch to a conversational graph: the model labels the turn, the graph
routes it, and the branch is another graph embedded as a subgraph — which can itself
pause and ask the user a clarifying question. The two things that made it safe were (1)
grounding every identifier the model returns against what the user actually said or was
shown, and (2) keeping the subgraph's page text out of the checkpoints by resuming
through the parent's checkpoint instead — we proved that with a restart test that
rebuilds the saver from the database and finishes the paused run."

## Check yourself

1. Why does the conditional edge route, not the model?
2. What must be true of a node that sits before an `interrupt()` inside a subgraph?
3. Where does a paused subgraph turn actually persist when the subgraph is compiled
   `checkpointer=False`?
4. How does "tell me about the second one" become a grounded lookup?
5. What stops the model from researching an ABN it invented?
6. What do the research nodes emit so the chat shows live progress, and what must the
   events never carry?
7. What does the chat answer gain for a lookup turn, and what does the search page's
   provider card gain?

**Answers.** 1. The model only labels the turn; the parser verifies the label and the
conditional edge picks the branch — code decides, so one prompt change cannot rewire
control flow. 2. Deterministic and side-effect-free: on resume the subgraph re-runs from
its start and the pre-interrupt work executes again (a register read here). 3. Nowhere
in the subgraph — only the parent chat graph's checkpoint under the conversation's
thread; the restart test proves the resume survives a rebuilt saver. 4. The rewrite
stage rewrites it into a question that names the provider the previous page showed,
including its ABN; the ABN then appears in the question text, so the guard accepts it
(the thread's shown ABNs are the fallback). 5. The domain guard: an ABN is accepted only
when its 11 digits appear in the question text or belong to a provider shown earlier in
the thread; anything else is a rejection reason and the turn refuses without researching.
6. One custom `progress` event per node through `get_stream_writer()` — counts and URLs
only, never page text; the API's event mapping forwards only those messages. 7. The
answer gains the optional `dossier` (register facts, verbatim quotes, catalogue prices,
neutral flags) and the card's Refresh action; each provider card in a search answer
gains "Tell me about this provider", which sends the lookup as a chat message.

## Numbers

- Default `uv run pytest`: 1121 passed / 33 skipped (+~30 tests: parser guards, the
  chat lookup branch, the subgraph pause/resume/re-ask, progress events, the Postgres
  restart test, API and stream coverage). Postgres backend: 1165 passed / 4 skipped —
  including the restart test that pauses on `choose_provider`, rebuilds the saver and
  graph over the same database, and resumes to a dossier.
- Eval gate (`pytest -m eval --no-cov`): see below — intent accuracy 7/7 suites green
  including the new `lookup_accuracy` floor (6 lookup cases, 1.0), the /ask refusal
  floor back at 1.0 after the empty-lookup fix, chat golden 15/17 follow-ups ≥ 0.85
  floor with refusals 3/3, all captures re-recorded under the new prompt.
- Vitest: 62 tests (+9: dossier card fresh/cached/limit/no-website/not-on-register,
  choose-provider buttons, progress list, refresh, card action); production bundle
  275.5 kB / 81.7 kB gzip.
- Live demo (2026-12-15, fallback `LLM_MODEL` after the configured model's daily
  quota): all seven exchanges in `docs/demo.md` run as written — search, follow-up,
  research by position (~11 s on stored pages), cached second request (~2.2 s with the
  Postgres findings cache), refused opinion (1 step, no research), ambiguous-name pause
  with the register's own two Allcare candidates, ambiguous-suburb pause; screenshots
  `dossier-*` and `chat-provider-*` at 1440/375 px.
- Zero new Python dependencies; the captures ran on `gemini-3.5-flash-lite` (the
  configured model's daily quota was exhausted — per the documented fallback, no model
  name is committed).
