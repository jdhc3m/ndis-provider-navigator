/**
 * Fixture-backed client for development and screenshots on machines without a model
 * endpoint. Only reachable when `VITE_MOCK_API=1` at build time (see `src/api/index.ts`);
 * a normal production build never includes this module.
 */
import {
  ApiError,
  type ChatOut,
  type ChatStreamHandlers,
  type ChatTurnOut,
  type NavigatorApi,
} from './client'
import {
  AMBIGUOUS,
  AMBIGUOUS_MESSAGE,
  ANSWER,
  DOSSIER_LIMIT_HIT,
  DOSSIER_NO_WEBSITE,
  EMPTY,
  ERROR_DETAIL,
  ERROR_STATUS,
  LOCALITY,
  META,
  PENDING_LOCALITY,
  PENDING_PROVIDER,
  REFUSAL,
  REPLY_1,
  REPLY_2,
  REPLY_DOSSIER,
  REPLY_DOSSIER_CACHED,
  REPLY_NOT_ON_REGISTER,
  REPLY_PENDING,
  REPLY_PROVIDER_PENDING,
  REPLY_REFUSAL,
  REPLY_RESUMED,
  SERVICE,
  THREAD_FULL_DETAIL,
  THREAD_NOT_FOUND_DETAIL,
  UNKNOWN_SERVICE,
} from './fixtures'

export const MOCK_SCENARIOS = [
  'answer',
  'refusal',
  'empty',
  'error',
  'locality',
  'ambiguous',
  'service',
  'unknown-service',
  'thread-not-found',
  'thread-full',
  'pending',
  'dossier',
  'dossier-cached',
  'dossier-limits',
  'dossier-no-website',
  'dossier-not-on-register',
  'provider-ambiguous',
] as const
export type MockScenario = (typeof MOCK_SCENARIOS)[number]

export function isMockScenario(value: string | null): value is MockScenario {
  return (MOCK_SCENARIOS as readonly string[]).includes(value ?? '')
}

/** The replies one mock conversation produces, in order: the full answer, the rewritten
 * follow-up, then a refusal inside the conversation. A thread's turn count picks the
 * reply, so any message sent as the second turn is answered as the follow-up fixture. */
const CONVERSATION_REPLIES: readonly ChatOut[] = [REPLY_1, REPLY_2, REPLY_REFUSAL]

/** The answer of a resumed turn: the fixture's answer is always set by construction. */
function resumedAnswer(): NonNullable<ChatOut['answer']> {
  const answer = REPLY_RESUMED.answer
  if (answer === null) {
    throw new Error('the resumed fixture carries no answer')
  }
  return answer
}

/** The dossier reply's answer and dossier, set by construction. */
function dossierReply(): {
  answer: NonNullable<ChatOut['answer']>
  dossier: NonNullable<ChatOut['dossier']>
} {
  if (REPLY_DOSSIER.answer === null || REPLY_DOSSIER.dossier === null) {
    throw new Error('the dossier fixture carries no answer or dossier')
  }
  return { answer: REPLY_DOSSIER.answer, dossier: REPLY_DOSSIER.dossier }
}

/** One stored turn from an answered reply; the mock replies always carry an answer. */
function answeredTurn(message: string, reply: ChatOut): ChatTurnOut {
  if (reply.answer === null || reply.standalone_question === null) {
    throw new Error('a mock reply answered without an answer')
  }
  return {
    message,
    standalone_question: reply.standalone_question,
    rewritten: reply.rewritten,
    rewrite_reason: reply.rewrite_reason,
    answer: reply.answer,
    dossier: reply.dossier,
  }
}

/** The replies the research scenarios return for any chat message, in scenario order:
 * the fresh dossier, the cached second request, the page-limit dossier, the provider
 * with no website, and the not-on-register refusal. */
const DOSSIER_REPLIES: Record<string, ChatOut> = {
  dossier: REPLY_DOSSIER,
  'dossier-cached': REPLY_DOSSIER_CACHED,
  'dossier-limits': { ...REPLY_DOSSIER, dossier: DOSSIER_LIMIT_HIT },
  'dossier-no-website': { ...REPLY_DOSSIER, dossier: DOSSIER_NO_WEBSITE },
  'dossier-not-on-register': REPLY_NOT_ON_REGISTER,
}

/** The progress messages a research run emits while it works (the resume scenarios'
 * streamed turn shows them before the steps). */
const RESEARCH_PROGRESS = [
  'Resolving Example Therapy Pty Ltd',
  'Reading register facts for ABN 11111111111',
  'Reading page 1 of 2: https://example.org/example-therapy',
  'Checking evidence (2 findings)',
  'Pricing 2 services from the catalogue',
  'Saving 9 findings',
]

/** What the resume endpoint answers when the thread waits for nothing. */
const NOTHING_PENDING_DETAIL = {
  reason: 'nothing_pending',
  message: 'this conversation is not waiting for an answer',
} as const

/** A mock reply as the streamed events the page handles: its steps first, then the
 * terminal answer or pending question (the fixtures always carry a full reply). */
function emitReply(reply: ChatOut, handlers: ChatStreamHandlers): void {
  for (const step of reply.answer?.steps ?? []) {
    handlers.onStep({ type: 'step', node: step.kind, summary: step.output_summary, ms: step.ms })
  }
  if (reply.status === 'needs_input' && reply.pending !== null) {
    handlers.onNeedsInput({ ...reply, type: 'needs_input' })
    return
  }
  handlers.onAnswer({ ...reply, type: 'answer' })
}

let mockThreadCounter = 0

export function createMockClient(scenario: MockScenario): NavigatorApi {
  // Per-client conversation state, like the server's in-memory checkpointer: the chat
  // tab keeps only the thread id, the mock holds the turns behind it.
  const threads = new Map<string, ChatTurnOut[]>()
  const chatLost = scenario === 'thread-not-found'
  const chatIsFull = scenario === 'thread-full'
  const chatErrors = scenario === 'error'
  const chatPauses = scenario === 'pending'
  const chatResearches = scenario.startsWith('dossier')
  const chatChoosesProvider = scenario === 'provider-ambiguous'
  // The threads of the pausing scenario that were already answered, with the option
  // that answered them, so a reload restores the completed turn.
  const paused = new Map<string, ChatTurnOut>()
  // The threads whose turn is paused and waiting for a choice: the resume needs the
  // thread to exist even though nothing is stored yet.
  const pendingThreads = new Set<string>()
  const api: Omit<NavigatorApi, 'chatStream' | 'resumeChatStream'> = {
    meta: () => Promise.resolve(META),
    ask: (question: string) => {
      switch (scenario) {
        case 'answer':
          return Promise.resolve({ ...ANSWER, question })
        case 'refusal':
          return Promise.resolve({ ...REFUSAL, question })
        case 'empty':
          return Promise.resolve({ ...EMPTY, question })
        case 'locality':
          return Promise.resolve({ ...LOCALITY, question })
        case 'ambiguous':
          return Promise.resolve({ ...AMBIGUOUS, question })
        case 'service':
          return Promise.resolve({ ...SERVICE, question })
        case 'unknown-service':
          return Promise.resolve({ ...UNKNOWN_SERVICE, question })
        case 'error':
        case 'pending':
          return Promise.reject(new ApiError(ERROR_STATUS, ERROR_DETAIL))
        case 'dossier':
        case 'dossier-cached':
        case 'dossier-limits':
        case 'dossier-no-website':
        case 'dossier-not-on-register':
        case 'provider-ambiguous':
        case 'thread-not-found':
        case 'thread-full':
          return Promise.resolve({ ...ANSWER, question })
      }
    },
    chat: (message: string, threadId: string | null) => {
      if (chatErrors) {
        return Promise.reject(new ApiError(ERROR_STATUS, ERROR_DETAIL))
      }
      if (chatLost) {
        return Promise.reject(new ApiError(404, { ...THREAD_NOT_FOUND_DETAIL }))
      }
      if (chatIsFull) {
        return Promise.reject(new ApiError(409, { ...THREAD_FULL_DETAIL }))
      }
      if (threadId !== null && !threads.has(threadId) && !paused.has(threadId)) {
        return Promise.reject(new ApiError(404, { ...THREAD_NOT_FOUND_DETAIL }))
      }
      const id = threadId ?? `mock-thread-${String(++mockThreadCounter).padStart(3, '0')}`
      if (chatPauses) {
        // The whole conversation is one paused turn: the first message asks which
        // Paddington the user meant, and only the resume stores the turn.
        pendingThreads.add(id)
        return Promise.resolve({ ...REPLY_PENDING, thread_id: id })
      }
      if (chatChoosesProvider) {
        // The lookup paused on an ambiguous name: the question stays until the choice.
        pendingThreads.add(id)
        return Promise.resolve({ ...REPLY_PROVIDER_PENDING, thread_id: id })
      }
      if (chatResearches) {
        const reply = DOSSIER_REPLIES[scenario] ?? REPLY_DOSSIER
        return Promise.resolve({ ...reply, thread_id: id })
      }
      const turns = threads.get(id) ?? []
      const reply =
        CONVERSATION_REPLIES[Math.min(turns.length, CONVERSATION_REPLIES.length - 1)] ?? REPLY_1
      const turn = answeredTurn(message, reply)
      threads.set(id, [...turns, turn])
      return Promise.resolve({ ...reply, thread_id: id })
    },
    resumeChat: (threadId: string, optionId: string) => {
      if (chatChoosesProvider) {
        // The provider choice completes the paused lookup turn with the chosen
        // provider's dossier; the option label reads as the user's message.
        if (!threads.has(threadId) && !paused.has(threadId) && !pendingThreads.has(threadId)) {
          return Promise.reject(new ApiError(404, { ...THREAD_NOT_FOUND_DETAIL }))
        }
        const label =
          PENDING_PROVIDER.options.find((option) => option.id === optionId)?.label ??
          'Twin Support Services'
        const reply = dossierReply()
        const turn: ChatTurnOut = {
          message: label,
          standalone_question: REPLY_PROVIDER_PENDING.standalone_question ?? label,
          rewritten: false,
          rewrite_reason: null,
          answer: reply.answer,
          dossier: reply.dossier,
        }
        paused.set(threadId, turn)
        return Promise.resolve({
          thread_id: threadId,
          status: 'answered',
          standalone_question: turn.standalone_question,
          rewritten: false,
          rewrite_reason: null,
          answer: reply.answer,
          dossier: reply.dossier,
          pending: null,
        })
      }
      if (!chatPauses) {
        // Only the pausing scenario has a pending question; every other thread waits
        // for nothing, exactly as the API refuses.
        return Promise.reject(new ApiError(409, { ...NOTHING_PENDING_DETAIL }))
      }
      if (!threads.has(threadId) && !paused.has(threadId) && !pendingThreads.has(threadId)) {
        return Promise.reject(new ApiError(404, { ...THREAD_NOT_FOUND_DETAIL }))
      }
      const [stateCode, postcode] = optionId.split('-')
      const state = (stateCode ?? 'qld').toUpperCase()
      const turn: ChatTurnOut = {
        message: state === 'NSW' ? 'NSW 2021' : `QLD ${postcode ?? '4064'}`,
        standalone_question: REPLY_RESUMED.standalone_question ?? AMBIGUOUS_MESSAGE,
        rewritten: false,
        rewrite_reason: null,
        answer: {
          ...resumedAnswer(),
          locality: {
            name: 'Paddington',
            outcome: 'resolved',
            state,
            postcode: postcode ?? '4064',
            candidates: [],
          },
        },
      }
      paused.set(threadId, turn)
      return Promise.resolve({ ...REPLY_RESUMED, thread_id: threadId, answer: turn.answer })
    },
    getThread: (threadId: string) => {
      if (
        chatLost ||
        (!threads.has(threadId) && !paused.has(threadId) && !pendingThreads.has(threadId))
      ) {
        return Promise.reject(new ApiError(404, { ...THREAD_NOT_FOUND_DETAIL }))
      }
      if (chatPauses || chatChoosesProvider) {
        const answered = paused.get(threadId)
        return Promise.resolve({
          thread_id: threadId,
          turns: answered ? [answered] : [],
          pending: answered ? null : chatChoosesProvider ? PENDING_PROVIDER : PENDING_LOCALITY,
        })
      }
      const turns = threads.get(threadId) ?? []
      return Promise.resolve({ thread_id: threadId, turns, pending: null })
    },
  }
  return {
    ...api,
    chatStream: async (message, threadId, handlers) => {
      const reply = await api.chat(message, threadId)
      if (chatResearches || (chatChoosesProvider && reply.status === 'answered')) {
        for (const progressMessage of RESEARCH_PROGRESS) {
          handlers.onProgress?.({ type: 'progress', message: progressMessage })
        }
      }
      emitReply(reply, handlers)
    },
    resumeChatStream: async (threadId, optionId, handlers) => {
      const reply = await api.resumeChat(threadId, optionId)
      if (chatResearches || chatChoosesProvider) {
        for (const progressMessage of RESEARCH_PROGRESS) {
          handlers.onProgress?.({ type: 'progress', message: progressMessage })
        }
      }
      emitReply(reply, handlers)
    },
  }
}
