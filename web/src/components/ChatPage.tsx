import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react'

import {
  ApiError,
  type AnswerEvent,
  type ChatOptionOut,
  type ChatOut,
  type ChatStreamHandlers,
  type ChatTurnOut,
  type ErrorEvent,
  type MetaOut,
  type NavigatorApi,
  type NeedsInputEvent,
  type PendingOut,
  replyFromEvent,
  type StepEvent,
} from '../api/client'
import { lookupMessageOf } from '../format'
import { CHAT_EXAMPLE_QUESTIONS } from '../examples'
import { AnswerResult } from './AnswerResult'
import { AssistantAvatar } from './AssistantAvatar'
import { ChatComposer } from './ChatComposer'
import { ErrorState } from './ErrorState'

interface ChatPageProps {
  client: NavigatorApi
  meta: MetaOut | null
}

/** The browser keeps only the thread id; the conversation itself lives in the server's
 * graph state and is fetched again from `GET /chat/{thread_id}` after a reload. */
const THREAD_STORAGE_KEY = 'ndis-provider-navigator-thread'

function readStoredThreadId(): string | null {
  try {
    return window.localStorage.getItem(THREAD_STORAGE_KEY)
  } catch {
    return null
  }
}

function writeStoredThreadId(threadId: string): void {
  try {
    window.localStorage.setItem(THREAD_STORAGE_KEY, threadId)
  } catch {
    // Storage may be unavailable (private mode); the conversation still works this session.
  }
}

function clearStoredThreadId(): void {
  try {
    window.localStorage.removeItem(THREAD_STORAGE_KEY)
  } catch {
    // Nothing to clear then.
  }
}

function threadNotFound(error: unknown): boolean {
  return error instanceof ApiError && error.reason === 'thread_not_found'
}

/** One stored turn from an answered reply: the answer is required, and the standalone
 * question always names the message it was understood as. A lookup turn carries the
 * researched dossier beside its answer. */
function turnFromReply(message: string, reply: ChatOut): ChatTurnOut | null {
  if (reply.answer === null) {
    return null
  }
  return {
    message,
    standalone_question: reply.standalone_question ?? message,
    rewritten: reply.rewritten,
    rewrite_reason: reply.rewrite_reason,
    answer: reply.answer,
    dossier: reply.dossier,
  }
}

/** Reduced-motion users get an instant jump instead of a smooth scroll. */
function prefersReducedMotion(): boolean {
  return (
    typeof window.matchMedia === 'function' &&
    window.matchMedia('(prefers-reduced-motion: reduce)').matches
  )
}

/** One line in the live progress list while a turn streams: a finished graph step (its
 * node name and the short summary the answer itself will record) or a custom progress
 * note. Display-only — the answer event is what the page trusts. */
interface LiveStep {
  key: string
  node: string
  summary: string
}

type RestoreState =
  { status: 'restoring' } | { status: 'ready' } | { status: 'error'; error: unknown }

/** The chat tab: a conversation view over `POST /chat`, restored from the server after
 * a reload, with the example chips, the thread notices and the composer. */
export function ChatPage({ client, meta }: ChatPageProps) {
  const [initialThreadId] = useState(readStoredThreadId)
  const [restore, setRestore] = useState<RestoreState>(() =>
    initialThreadId ? { status: 'restoring' } : { status: 'ready' },
  )
  const [threadId, setThreadId] = useState<string | null>(initialThreadId)
  const [turns, setTurns] = useState<ChatTurnOut[]>([])
  const [draft, setDraft] = useState('')
  const [pending, setPending] = useState<string | null>(null)
  // The question a paused turn waits on, and the message that asked it (the server
  // stores neither in the turns until the turn completes; after a reload only the
  // question itself comes back, so the asked message is gone by design).
  const [pendingQuestion, setPendingQuestion] = useState<PendingOut | null>(null)
  const [askedMessage, setAskedMessage] = useState<string | null>(null)
  // The option id being submitted, which disables the buttons until the turn lands.
  const [resuming, setResuming] = useState<string | null>(null)
  const [resumeFailure, setResumeFailure] = useState<{
    option: ChatOptionOut
    error: unknown
  } | null>(null)
  const [failed, setFailed] = useState<{ message: string; error: unknown } | null>(null)
  const [notKept, setNotKept] = useState(false)
  const [threadFullError, setThreadFullError] = useState<ApiError | null>(null)
  const [restoreAttempt, setRestoreAttempt] = useState(0)
  // The steps the running turn has finished, shown live in the reply area and cleared on
  // the terminal event (when the answer's own "How this answer was built" takes over).
  const [liveSteps, setLiveSteps] = useState<LiveStep[]>([])
  const composerRef = useRef<HTMLTextAreaElement | null>(null)
  const logEndRef = useRef<HTMLDivElement | null>(null)
  // Bumped whenever the conversation is abandoned ("New chat", a lost thread): any
  // reply or restore that was still in flight belongs to the old conversation and must
  // not touch its state or the stored thread id.
  const generationRef = useRef(0)

  /** A conversation with nothing behind it: empty server thread, cleared storage, and —
   * when the old thread could not be restored — the notice that explains why. */
  const startFresh = useCallback((notKeptNotice: boolean) => {
    generationRef.current += 1
    setThreadId(null)
    setTurns([])
    setPending(null)
    setPendingQuestion(null)
    setAskedMessage(null)
    setResuming(null)
    setResumeFailure(null)
    setFailed(null)
    setThreadFullError(null)
    setLiveSteps([])
    setNotKept(notKeptNotice)
    setDraft('')
    clearStoredThreadId()
  }, [])

  useEffect(() => {
    if (initialThreadId === null) {
      return
    }
    let cancelled = false
    const generation = generationRef.current
    client.getThread(initialThreadId).then(
      (thread) => {
        if (cancelled) {
          return
        }
        setRestore({ status: 'ready' })
        if (generationRef.current !== generation) {
          return
        }
        setTurns(thread.turns)
        setPendingQuestion(thread.pending ?? null)
        setAskedMessage(null)
      },
      (error: unknown) => {
        if (cancelled) {
          return
        }
        if (threadNotFound(error)) {
          setRestore({ status: 'ready' })
          startFresh(true)
        } else if (generationRef.current !== generation) {
          // The restore was abandoned mid-flight; there is nothing left to surface.
          setRestore({ status: 'ready' })
        } else {
          setRestore({ status: 'error', error })
        }
      },
    )
    return () => {
      cancelled = true
    }
    // The restore runs on mount and on an explicit retry (the attempt counter), from the
    // thread id the page arrived with; later thread changes go through `startFresh` and
    // `send`, never through this effect.
  }, [client, initialThreadId, restoreAttempt, startFresh])

  const appendStep = useCallback((generation: number, node: string, summary: string) => {
    if (generationRef.current !== generation) {
      return
    }
    setLiveSteps((previous) => [...previous, { key: `${previous.length}`, node, summary }])
  }, [])

  /** A terminal `error` event: the run failed but the server answered, so show the same
   * notices the plain endpoint's HTTP errors drive. */
  const handleStreamError = useCallback(
    (message: string, generation: number, error: ErrorEvent) => {
      if (generationRef.current !== generation) {
        return
      }
      setPending(null)
      setLiveSteps([])
      if (error.reason === 'thread_not_found') {
        startFresh(true)
      } else if (error.reason === 'thread_full') {
        setThreadFullError(new ApiError(409, { reason: error.reason, message: error.message }))
      } else {
        setFailed({ message, error: new ApiError(502, error.message) })
      }
      setDraft(message)
      composerRef.current?.focus()
    },
    [startFresh],
  )

  /** A broken stream (the connection died before any terminal event): fetch the thread
   * once and show what the server saved, or the error state when there is nothing. */
  const recoverBrokenStream = useCallback(
    async (message: string, threadId: string | null, generation: number, error: unknown) => {
      if (generationRef.current !== generation) {
        return
      }
      setPending(null)
      setLiveSteps([])
      if (threadId === null) {
        setFailed({ message, error })
        setDraft(message)
        composerRef.current?.focus()
        return
      }
      try {
        const thread = await client.getThread(threadId)
        if (generationRef.current !== generation) {
          return
        }
        setTurns(thread.turns)
        setPendingQuestion(thread.pending ?? null)
        setAskedMessage(null)
        composerRef.current?.focus()
      } catch (fetchError) {
        if (generationRef.current !== generation) {
          return
        }
        if (threadNotFound(fetchError)) {
          startFresh(true)
        } else {
          setFailed({ message, error: fetchError })
        }
        setDraft(message)
        composerRef.current?.focus()
      }
    },
    [client, startFresh],
  )

  const send = useCallback(
    (text: string, refresh = false) => {
      const message = text.trim()
      if (
        pending !== null ||
        threadFullError !== null ||
        message.length < 3 ||
        message.length > 500
      ) {
        return
      }
      const generation = generationRef.current
      setDraft('')
      setPending(message)
      setFailed(null)
      setNotKept(false)
      // A new message instead of an answer: the pending question is dropped and the
      // message is handled as a normal turn from the start.
      setPendingQuestion(null)
      setAskedMessage(null)
      setResumeFailure(null)
      setLiveSteps([])
      const handlers: ChatStreamHandlers = {
        onStep: (step: StepEvent) => {
          appendStep(generation, step.node, step.summary)
        },
        onProgress: (progress) => {
          appendStep(generation, '', progress.message)
        },
        onNeedsInput: (reply: NeedsInputEvent) => {
          if (generationRef.current !== generation) {
            return
          }
          // The turn stopped to ask which place the user meant: the question shows under
          // the message, and nothing is stored until it is answered.
          setThreadId(reply.thread_id)
          writeStoredThreadId(reply.thread_id)
          setPendingQuestion(replyFromEvent(reply).pending)
          setAskedMessage(message)
          setPending(null)
          setLiveSteps([])
          composerRef.current?.focus()
        },
        onAnswer: (reply: AnswerEvent) => {
          if (generationRef.current !== generation) {
            return
          }
          setThreadId(reply.thread_id)
          writeStoredThreadId(reply.thread_id)
          const turn = turnFromReply(message, replyFromEvent(reply))
          if (turn !== null) {
            setTurns((previous) => [...previous, turn])
          }
          setPending(null)
          setLiveSteps([])
          composerRef.current?.focus()
        },
        onError: (error: ErrorEvent) => {
          handleStreamError(message, generation, error)
        },
      }
      client.chatStream(message, threadId, handlers, refresh).catch((error: unknown) => {
        void recoverBrokenStream(message, threadId, generation, error)
      })
    },
    [
      appendStep,
      client,
      handleStreamError,
      pending,
      recoverBrokenStream,
      threadFullError,
      threadId,
    ],
  )

  const chooseOption = useCallback(
    (option: ChatOptionOut) => {
      if (threadId === null || resuming !== null || pendingQuestion === null) {
        return
      }
      const generation = generationRef.current
      setResuming(option.id)
      setResumeFailure(null)
      setLiveSteps([])
      const handlers: ChatStreamHandlers = {
        onStep: (step: StepEvent) => {
          appendStep(generation, step.node, step.summary)
        },
        onProgress: (progress) => {
          appendStep(generation, '', progress.message)
        },
        onNeedsInput: (reply: NeedsInputEvent) => {
          if (generationRef.current !== generation) {
            return
          }
          // The answer named none of the options: the same question, asked again with the
          // reason, and the buttons still there.
          setResuming(null)
          setPendingQuestion(replyFromEvent(reply).pending)
          setAskedMessage(null)
          setLiveSteps([])
          composerRef.current?.focus()
        },
        onAnswer: (reply: AnswerEvent) => {
          if (generationRef.current !== generation) {
            return
          }
          setResuming(null)
          setPendingQuestion(null)
          setAskedMessage(null)
          // The chosen option reads as the user's message; the same turn continues below
          // it with the answer.
          const turn = turnFromReply(option.label, replyFromEvent(reply))
          if (turn !== null) {
            setTurns((previous) => [...previous, turn])
          }
          setLiveSteps([])
          composerRef.current?.focus()
        },
        onError: (error: ErrorEvent) => {
          if (generationRef.current !== generation) {
            return
          }
          setResuming(null)
          setLiveSteps([])
          setResumeFailure({ option, error: new ApiError(502, error.message) })
        },
      }
      client.resumeChatStream(threadId, option.id, handlers).catch((error: unknown) => {
        if (generationRef.current !== generation) {
          return
        }
        setResuming(null)
        setLiveSteps([])
        setResumeFailure({ option, error })
      })
    },
    [appendStep, client, pendingQuestion, resuming, threadId],
  )

  useEffect(() => {
    const hasContent =
      turns.length > 0 ||
      pending !== null ||
      failed !== null ||
      pendingQuestion !== null ||
      liveSteps.length > 0
    if (!hasContent) {
      return
    }
    const end = logEndRef.current
    if (typeof end?.scrollIntoView !== 'function') {
      return
    }
    end.scrollIntoView({
      behavior: prefersReducedMotion() ? 'auto' : 'smooth',
      block: 'end',
    })
  }, [turns.length, pending, failed, pendingQuestion, askedMessage, liveSteps.length])

  const restoring = restore.status === 'restoring'
  const emptyConversation =
    restore.status === 'ready' &&
    turns.length === 0 &&
    pending === null &&
    failed === null &&
    pendingQuestion === null

  return (
    <div className="mx-auto flex w-full max-w-3xl flex-col gap-3">
      <section
        aria-label="Chat with the NDIS Provider Navigator"
        className="flex h-[min(78vh,760px)] min-h-[480px] flex-col overflow-hidden rounded-2xl border border-border bg-card shadow-xl"
      >
        <div className="flex items-center gap-3 border-b border-border bg-primary px-4 py-3 text-on-primary sm:px-5">
          <AssistantAvatar className="bg-card/10 text-on-primary" />
          <div className="min-w-0 flex-1">
            <h2 className="text-base leading-tight font-bold">NDIS Provider Navigator</h2>
            <p className="text-xs text-on-primary/80">
              Grounded answers from the register, catalogue and pricing rules
            </p>
          </div>
          {(threadId !== null || turns.length > 0) && !threadFullError && (
            <button
              type="button"
              onClick={() => {
                startFresh(false)
                composerRef.current?.focus()
              }}
              className="tap-target transition-colors-fast inline-flex cursor-pointer items-center rounded-md border border-on-primary/40 px-3 text-sm font-bold text-on-primary hover:bg-on-primary/10"
            >
              New chat
            </button>
          )}
        </div>
        <div className="flex flex-1 flex-col gap-4 overflow-y-auto bg-background px-4 py-4 sm:px-5">
          {notKept && (
            <div
              role="status"
              aria-label="Conversation not kept"
              className="rounded-lg border-l-4 border-warning bg-warning-tint p-4 text-sm text-warning"
            >
              <span className="font-bold">Conversation not kept: </span>that conversation is no
              longer on the server — it may have been lost in a restart. Your next message starts a
              new one.
            </div>
          )}
          {threadFullError && (
            <div
              role="alert"
              aria-label="Conversation full"
              className="flex flex-col gap-3 rounded-lg border-2 border-destructive bg-destructive-tint p-4"
            >
              <p className="text-sm text-foreground">
                <span className="font-bold text-destructive-text">Conversation full: </span>
                {threadFullError.detail ?? 'the thread holds its maximum number of turns'}
              </p>
              <div>
                <button
                  type="button"
                  onClick={() => {
                    startFresh(false)
                    composerRef.current?.focus()
                  }}
                  className="tap-target transition-colors-fast cursor-pointer rounded-md bg-accent px-4 font-bold text-on-accent hover:bg-primary"
                >
                  New chat
                </button>
              </div>
            </div>
          )}
          {restore.status === 'error' && (
            <ErrorState
              error={restore.error}
              onRetry={() => {
                setRestoreAttempt((attempt) => attempt + 1)
              }}
            />
          )}
          {restoring && (
            <div
              role="status"
              aria-busy="true"
              className="rounded-lg border border-border bg-card p-5 text-sm text-muted-foreground"
            >
              Restoring your conversation…
            </div>
          )}
          <div role="log" aria-label="Conversation" className="flex flex-col gap-6">
            {emptyConversation && <Greeting />}
            {turns.length > 0 && (
              <ol className="flex flex-col gap-6">
                {turns.map((turn, index) => {
                  const dossier = turn.dossier ?? null
                  return (
                    <li key={`${turn.message}-${index}`} className="flex flex-col gap-3">
                      <UserMessage message={turn.message} />
                      <AssistantMessage>
                        <AnswerResult
                          answer={turn.answer}
                          meta={meta}
                          onPickExample={setDraft}
                          onAsk={send}
                          examples={CHAT_EXAMPLE_QUESTIONS}
                          dossier={dossier}
                          busy={pending !== null}
                          onRefreshDossier={
                            dossier
                              ? () => {
                                  send(lookupMessageOf(dossier), true)
                                }
                              : undefined
                          }
                          onProviderAsk={(abn, name) => {
                            send(`Tell me about ${name} (ABN ${abn}).`)
                          }}
                          understoodExtra={
                            turn.rewritten ? (
                              <p className="text-sm text-muted-foreground">
                                Follow-up understood as{' '}
                                <span className="font-bold text-foreground">
                                  &ldquo;{turn.standalone_question}&rdquo;
                                </span>{' '}
                                — the conversation context was carried over.
                              </p>
                            ) : turn.rewrite_reason ? (
                              <p className="text-sm text-warning">
                                The follow-up could not be rewritten ({turn.rewrite_reason}), so it
                                was answered exactly as written.
                              </p>
                            ) : null
                          }
                        />
                      </AssistantMessage>
                    </li>
                  )
                })}
              </ol>
            )}
            {pending !== null && <PendingTurn message={pending} steps={liveSteps} />}
            {pending === null && resuming !== null && pendingQuestion !== null && (
              <ResumeTurn steps={liveSteps} />
            )}
            {askedMessage !== null && pendingQuestion !== null && (
              <UserMessage message={askedMessage} />
            )}
            {pendingQuestion !== null && (
              <PendingQuestion
                pending={pendingQuestion}
                busy={resuming !== null || pending !== null}
                onChoose={chooseOption}
              />
            )}
            {resumeFailure && (
              <div className="flex flex-col gap-3">
                <UserMessage message={resumeFailure.option.label} />
                <AssistantMessage>
                  <ErrorState
                    error={resumeFailure.error}
                    onRetry={() => {
                      const option = resumeFailure.option
                      setResumeFailure(null)
                      chooseOption(option)
                    }}
                  />
                </AssistantMessage>
              </div>
            )}
            {failed && (
              <div className="flex flex-col gap-3">
                <UserMessage message={failed.message} />
                <AssistantMessage>
                  <ErrorState
                    error={failed.error}
                    onRetry={() => {
                      const message = failed.message
                      setFailed(null)
                      send(message)
                    }}
                  />
                </AssistantMessage>
              </div>
            )}
            <div ref={logEndRef} aria-hidden="true" />
          </div>
        </div>
        <div className="border-t border-border bg-card px-4 py-3 sm:px-5">
          <ChatComposer
            value={draft}
            onChange={setDraft}
            onSend={() => {
              send(draft)
            }}
            busy={pending !== null}
            disabled={threadFullError !== null}
            examples={CHAT_EXAMPLE_QUESTIONS}
            showExamples={emptyConversation}
            ref={composerRef}
          />
        </div>
      </section>
      <p className="px-1 text-xs text-muted-foreground">
        Messages are kept on the server for this conversation only and are lost when the server
        restarts. Nothing is stored in this browser except the conversation&apos;s id.
      </p>
    </div>
  )
}

/** The first thing the conversation shows: an animated assistant icon and the greeting. */
function Greeting() {
  return (
    <div className="flex items-start gap-3">
      <AssistantAvatar animated />
      <div className="max-w-[85%] rounded-2xl rounded-tl-sm border border-border bg-card px-4 py-3 shadow-sm">
        <p className="text-base font-bold text-primary">Hi, can I help you?</p>
        <p className="mt-1 text-sm text-muted-foreground">
          Ask a first question, or start from an example below the box. Follow-up questions keep the
          conversation&apos;s context — the service carries it over for you.
        </p>
      </div>
    </div>
  )
}

function UserMessage({ message }: { message: string }) {
  return (
    <div className="flex justify-end">
      <p className="max-w-[85%] rounded-2xl rounded-br-sm bg-accent px-4 py-2.5 text-base whitespace-pre-line text-on-accent shadow-sm">
        {message}
      </p>
    </div>
  )
}

/** One assistant reply in the conversation: the avatar beside a card that holds the answer,
 * the progress list or the question being asked. */
function AssistantMessage({ children }: { children: ReactNode }) {
  return (
    <div className="flex items-start gap-3">
      <AssistantAvatar className="mt-1 size-8" />
      <div className="min-w-0 flex-1 rounded-2xl rounded-tl-sm border border-border bg-card p-4 shadow-sm">
        {children}
      </div>
    </div>
  )
}

function PendingTurn({ message, steps }: { message: string; steps: LiveStep[] }) {
  return (
    <div className="flex flex-col gap-3">
      <UserMessage message={message} />
      <AssistantMessage>
        <div
          role="status"
          aria-busy="true"
          aria-label="Working on your reply"
          className="flex flex-col gap-3 text-sm"
        >
          <p className="text-base font-bold text-primary">Working on your reply…</p>
          <p className="text-muted-foreground">
            A follow-up is rewritten with the conversation&apos;s context first, then the same
            deterministic pipeline as the search page runs. This can take several seconds.
          </p>
          <LiveSteps steps={steps} />
        </div>
      </AssistantMessage>
    </div>
  )
}

function ResumeTurn({ steps }: { steps: LiveStep[] }) {
  return (
    <AssistantMessage>
      <div
        role="status"
        aria-busy="true"
        aria-label="Working on your reply"
        className="flex flex-col gap-3 text-sm"
      >
        <p className="text-base font-bold text-primary">Working on your reply…</p>
        <LiveSteps steps={steps} />
      </div>
    </AssistantMessage>
  )
}

function LiveSteps({ steps }: { steps: LiveStep[] }) {
  if (steps.length === 0) {
    return null
  }
  return (
    <ol className="flex flex-col gap-1">
      {steps.map((step) => (
        <li key={step.key} className="flex items-baseline gap-2">
          <span aria-hidden="true" className="text-accent">
            •
          </span>
          {step.node !== '' && (
            <span className="font-mono text-xs font-bold text-primary">{step.node}</span>
          )}
          <span className="text-foreground">{step.summary}</span>
        </li>
      ))}
    </ol>
  )
}

interface PendingQuestionProps {
  pending: PendingOut
  /** A submit is in flight or a reply is being waited on: nothing more to choose. */
  busy: boolean
  onChoose: (option: ChatOptionOut) => void
}

/** The question a paused turn waits on, as the assistant's message with one button per
 * option — which place the user meant (ticket 18) or which provider (ticket 22). The
 * buttons go away once the turn is answered (the chosen option then reads as the user's
 * message) or dropped (a new message handled as a normal turn). */
function PendingQuestion({ pending, busy, onChoose }: PendingQuestionProps) {
  const isProvider = pending.kind === 'choose_provider'
  return (
    <AssistantMessage>
      <div
        role="status"
        aria-label="The assistant needs one detail"
        className="flex flex-col gap-3"
      >
        <p className="text-base font-bold text-primary">{pending.question}</p>
        {pending.reason !== null && (
          <p className="text-sm text-warning">
            That answer named none of the options — pick one of the{' '}
            {isProvider ? 'providers' : 'places'} below, or send a new message to drop the question.
          </p>
        )}
        <div
          role="group"
          aria-label={
            isProvider
              ? 'The providers the question could mean'
              : 'The places the question could mean'
          }
          className="flex flex-wrap gap-3"
        >
          {pending.options.map((option) => (
            <button
              key={option.id}
              type="button"
              disabled={busy}
              onClick={() => {
                onChoose(option)
              }}
              className="tap-target transition-colors-fast cursor-pointer rounded-md bg-accent px-4 font-bold text-on-accent hover:bg-primary disabled:cursor-not-allowed disabled:opacity-50"
            >
              {option.label}
            </button>
          ))}
        </div>
      </div>
    </AssistantMessage>
  )
}
