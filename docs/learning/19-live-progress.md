# 19 — Live progress: stream graph steps to the chat

Date: 2026-12-14. Issue #58, PR #95. Previous: [18 — clarifying questions](18-clarifying-questions.md).

## What we built

`POST /chat/stream` and `POST /chat/{thread_id}/resume/stream`: the same body
as the plain chat endpoints, answered as Server-Sent Events. Each graph step
reaches the page as it finishes — `step` (node, summary, milliseconds),
`progress` (custom in-node events, reserved for ticket 21), `needs_input`
(ticket 18's pending question), `answer` (the exact `POST /chat` payload) and
`error`. The stream ends after `answer`, `needs_input` or `error`. The chat
page reads the stream with `fetch` + a `ReadableStream`, lists finished steps
in a `role="status"` region, and collapses them into the existing "How this
answer was built" section when the answer lands. The plain endpoints stay
byte-identical — tests, evals and non-streaming clients keep using them.

## Concepts

- **`invoke()` vs `stream()`.** `invoke` returns once at the end; `stream`
  yields a value every time something happens. You choose what "something"
  means with stream modes: `updates` (after each node: name + changed keys),
  `custom` (anything a node sends mid-run via `get_stream_writer()`),
  `values` (whole state per step — more than a page needs) and `messages`
  (model tokens — not used: the answers are structured cards, not prose).
  This ticket uses `stream_mode=["updates","custom"], version="v2"`, where
  every chunk is a dict with `type`, `ns` and `data`.
- **Subgraphs.** `subgraphs=True` makes the embedded ticket-15 ask graph
  stream too; the `ns` field says which graph a chunk came from.
- **Server-Sent Events.** One long HTTP response made of small
  `event:`/`data:` blocks — the one streaming format that works over a POST
  (EventSource is GET-only, WebSockets need an upgrade; an Android `Flow`
  collect instead of one `await`).

## Decisions and why

- **Stream-mode API (v2), not `stream_events` (v3).** The stream-mode chunks
  map one-to-one onto SSE events; v3 adds callbacks machinery this page does
  not need.
- **The run happens in a worker thread under the chat turn-lock; the request
  thread only drains a queue.** Check + invoke stay atomic (ticket 18), and a
  client that disconnects mid-run only stops the reader — the run finishes,
  the `finally` releases the lock, the thread stays usable. Holding the lock
  in the SSE generator instead would leak it: Starlette never calls `close()`
  on a sync body iterated via `iterate_in_threadpool`.
- **One pure mapping, no new computation.** `stream_event_of` turns a chunk
  into an event; step summaries are the `Step` summaries the answer already
  records. Nothing new is computed for the stream and no page text or raw
  model payload is ever sent (asserted in tests).
- **Preflight failures stream as `error` events, not 404/409.** The check
  must sit under the lock inside the stream; the page maps the machine
  reasons. The plain endpoints keep their status codes unchanged.
- **`progress` plumbed but not emitted yet.** Nodes stay byte-identical;
  ticket 21's research nodes will be the first senders.
- **Web: no new dependency.** `fetch` + `ReadableStream` + a tiny SSE block
  parser; event types come from regenerated `schema.d.ts`, not hand-written
  TypeScript; the ticket-17 generation guard covers stale streams.

## How to say it in an interview

"We added live progress to the chat: the LangGraph run streams each finished
step over Server-Sent Events — one long POST response — while a worker thread
keeps the run under the conversation's turn lock so a client disconnect can't
corrupt it. The streamed answer is byte-identical to the plain JSON endpoint,
which stays the contract for tests and evals; the stream is display-only,
derived by one pure function from the graph's stream chunks, and no page text
ever leaves the server in an event."

## Check yourself

1. Why `stream_mode=["updates","custom"]` and not `values` or `messages`?
2. What does the `ns` field of a v2 chunk tell you, and which flag turns it on?
3. Why does the worker thread own the turn lock instead of the SSE generator?
4. A browser disconnects mid-run — what happens to the run, the lock, the thread?
5. Why can't the page use `EventSource` for this?
6. How does the page recover from a broken stream without losing the answer?
7. Why do unknown-thread and nothing-pending stream `error` events instead of 404/409?

**Answers.** 1. `values` resends the whole state per step and `messages`
streams prose tokens; the answers here are structured cards built
deterministically, and the page needs per-node summaries plus in-node custom
events. 2. Which graph (parent or subgraph) emitted the chunk;
`subgraphs=True`. 3. Starlette never calls `close()` on a sync body in its
threadpool iterator, so a lock acquired in the generator and released in
`finally` can leak on abandon; the worker owns it and its `finally` always
runs. 4. The run finishes, the lock releases, the thread stays usable — only
the reader stops. 5. `EventSource` is GET-only; the turn is a POST body. 6.
One `GET /chat/{thread_id}` fallback that shows the saved turn or the error
state. 7. The preflight must run under the lock inside the stream, after the
response headers are already sent — so the failure is an event with a machine
reason the page maps.

## Numbers

- 979 passed / 9 skipped default pytest (+20 tests), coverage 95.71%;
  eval gate 15 passed / 3 skipped (~13 min); 53 Vitest tests; 268 kB bundle
  (80 kB gzip); zero new dependencies.
- Live check (real LLM, real browser): first step event ~7.2 s after submit
  (intent parse dominates), answer ~8.8 s; rewrite follow-up turn ≤ 13 s.
- Streamed `answer` payload byte-identical to `POST /chat` (probe b).
