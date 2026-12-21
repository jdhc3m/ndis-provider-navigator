import { act, render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { ChatPage } from './ChatPage'
import type { ChatOut, ChatStreamHandlers, NavigatorApi } from '../api/client'
import {
  ANSWER,
  META,
  REPLY_1,
  REPLY_PENDING,
  REPLY_RESUMED,
  THREAD,
  THREAD_ID,
} from '../api/fixtures'

const QUESTION = 'Which providers in postcode 4101 offer speech pathology?'
const PADDINGTON = 'plan managers in Paddington'
const PADDINGTON_QUESTION = 'Which "Paddington" do you mean?'

/** A client whose stream is driven by the test: `chatStream`/`resumeChatStream` capture
 * their handlers and return a promise that settles when the test emits the terminal
 * event, so steps can be pushed one at a time. */
function drivenClient(overrides: Partial<NavigatorApi> = {}) {
  let handlers: ChatStreamHandlers | null = null
  let settle: (() => void) | null = null
  const chatStream = vi.fn(
    (_message: string, _threadId: string | null, streamed: ChatStreamHandlers) => {
      handlers = streamed
      return new Promise<void>((resolve) => {
        settle = resolve
      })
    },
  )
  let resumeHandlers: ChatStreamHandlers | null = null
  let resumeSettle: (() => void) | null = null
  const resumeChatStream = vi.fn(
    (_threadId: string, _optionId: string, streamed: ChatStreamHandlers) => {
      resumeHandlers = streamed
      return new Promise<void>((resolve) => {
        resumeSettle = resolve
      })
    },
  )
  const client: NavigatorApi = {
    meta: vi.fn(() => Promise.resolve(META)),
    ask: vi.fn(() => Promise.resolve(ANSWER)),
    chat: vi.fn(() => Promise.resolve(REPLY_1)),
    resumeChat: vi.fn(() => Promise.resolve(REPLY_RESUMED)),
    getThread: vi.fn(() => Promise.resolve(THREAD)),
    chatStream,
    resumeChatStream,
    ...overrides,
  }
  const settleStream = (finish: (() => void) | null) => {
    act(() => {
      finish?.()
    })
  }
  return {
    client,
    step: (node: string, summary: string) => {
      act(() => {
        handlers?.onStep({ type: 'step', node, summary, ms: 3 })
      })
    },
    answer: (reply: ChatOut) => {
      act(() => {
        handlers?.onAnswer({ ...reply, type: 'answer' })
      })
      settleStream(settle)
    },
    needsInput: (reply: ChatOut) => {
      act(() => {
        handlers?.onNeedsInput({ ...reply, type: 'needs_input' })
      })
      settleStream(settle)
    },
    error: (reason: string, message: string) => {
      act(() => {
        handlers?.onError({ type: 'error', reason, message })
      })
      settleStream(settle)
    },
    resumeAnswer: (reply: ChatOut) => {
      act(() => {
        resumeHandlers?.onAnswer({ ...reply, type: 'answer' })
      })
      settleStream(resumeSettle)
    },
  }
}

describe('ChatPage streaming', () => {
  beforeEach(() => {
    window.localStorage.clear()
  })
  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('opens with the animated assistant icon and the greeting, then drops it after the first answer', async () => {
    const user = userEvent.setup()
    const driver = drivenClient()
    const { container } = render(<ChatPage client={driver.client} meta={META} />)
    expect(screen.getByText('Hi, can I help you?')).toBeInTheDocument()
    expect(container.querySelector('.assistant-avatar-float')).not.toBeNull()
    expect(container.querySelector('.assistant-avatar-ring')).not.toBeNull()

    const composer = screen.getByLabelText<HTMLTextAreaElement>(/your message/i)
    await user.type(composer, QUESTION)
    await user.keyboard('{Enter}')
    driver.answer(REPLY_1)
    expect(await screen.findByText('Example Therapy Pty Ltd')).toBeInTheDocument()
    expect(screen.queryByText('Hi, can I help you?')).toBeNull()
  })

  it('lists finished steps one by one, then collapses them into the answer', async () => {
    const user = userEvent.setup()
    const driver = drivenClient()
    render(<ChatPage client={driver.client} meta={META} />)
    const composer = screen.getByLabelText<HTMLTextAreaElement>(/your message/i)
    await user.type(composer, QUESTION)
    await user.keyboard('{Enter}')

    const region = await screen.findByRole('status', { name: /working on your reply/i })
    expect(within(region).queryByText(/provider_filters/)).toBeNull()

    driver.step('parse_intent', 'provider_filters')
    expect(within(region).getByText('provider_filters')).toBeInTheDocument()
    driver.step('providers', '2 of 2 matching providers')
    expect(within(region).getByText('2 of 2 matching providers')).toBeInTheDocument()

    driver.answer(REPLY_1)
    // The live list is gone; the answer's own "How this answer was built" section is there.
    expect(screen.queryByRole('status', { name: /working on your reply/i })).toBeNull()
    expect(await screen.findByText('Example Therapy Pty Ltd')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /how this answer was built/i })).toBeInTheDocument()
  })

  it('shows the pending question and its buttons when the stream ends with needs_input', async () => {
    const user = userEvent.setup()
    const driver = drivenClient()
    render(<ChatPage client={driver.client} meta={META} />)
    const composer = screen.getByLabelText<HTMLTextAreaElement>(/your message/i)
    await user.type(composer, PADDINGTON)
    await user.keyboard('{Enter}')

    driver.needsInput(REPLY_PENDING)
    expect(await screen.findByText(PADDINGTON_QUESTION)).toBeInTheDocument()
    const group = screen.getByRole('group', { name: /the places the question could mean/i })
    expect(within(group).getByRole('button', { name: 'NSW 2021' })).toBeInTheDocument()

    await user.click(within(group).getByRole('button', { name: 'QLD 4064' }))
    driver.resumeAnswer(REPLY_RESUMED)
    expect(await screen.findByText('QLD 4064')).toBeInTheDocument()
    expect(screen.getByText('Example Therapy Pty Ltd')).toBeInTheDocument()
  })

  it('shows the error state with the draft kept when a new thread stream breaks', async () => {
    const user = userEvent.setup()
    const chatStream = vi.fn(() => Promise.reject(new TypeError('network request failed')))
    const driver = drivenClient({ chatStream })
    render(<ChatPage client={driver.client} meta={META} />)
    const composer = screen.getByLabelText<HTMLTextAreaElement>(/your message/i)
    await user.type(composer, QUESTION)
    await user.keyboard('{Enter}')

    const alert = await screen.findByRole('alert')
    expect(within(alert).getByText(/network request failed/i)).toBeInTheDocument()
    // There is no thread id to fetch, so the message stays as the draft to retry.
    expect(composer.value).toBe(QUESTION)
  })

  it('recovers a broken stream by fetching the saved thread once', async () => {
    const user = userEvent.setup()
    window.localStorage.setItem('ndis-provider-navigator-thread', THREAD_ID)
    const saved: typeof THREAD = {
      thread_id: THREAD_ID,
      turns: [
        ...THREAD.turns,
        {
          message: 'the reply the server saved',
          standalone_question: QUESTION,
          rewritten: false,
          rewrite_reason: null,
          answer: ANSWER,
        },
      ],
      pending: null,
    }
    const getThread = vi
      .fn<NavigatorApi['getThread']>()
      .mockResolvedValueOnce(THREAD)
      .mockResolvedValueOnce(saved)
    const chatStream = vi.fn(() => Promise.reject(new TypeError('the connection dropped')))
    const driver = drivenClient({ chatStream, getThread })
    render(<ChatPage client={driver.client} meta={META} />)

    const composer = screen.getByLabelText<HTMLTextAreaElement>(/your message/i)
    await user.type(composer, QUESTION)
    await user.keyboard('{Enter}')

    // The fallback fetched the thread once and showed what the server had saved.
    expect(await screen.findByText('the reply the server saved')).toBeInTheDocument()
    expect(getThread).toHaveBeenCalledTimes(2)
    expect(getThread).toHaveBeenLastCalledWith(THREAD_ID)
    expect(screen.queryByRole('alert')).toBeNull()
  })

  it('does not resurrect a cleared conversation when a stale stream lands after New chat', async () => {
    const user = userEvent.setup()
    window.localStorage.setItem('ndis-provider-navigator-thread', THREAD_ID)
    const driver = drivenClient()
    render(<ChatPage client={driver.client} meta={META} />)
    // A restored conversation, so the New chat control is on screen.
    expect((await screen.findAllByText('Example Therapy Pty Ltd')).length).toBeGreaterThanOrEqual(2)
    const composer = screen.getByLabelText<HTMLTextAreaElement>(/your message/i)
    await user.type(composer, QUESTION)
    await user.keyboard('{Enter}')
    driver.step('parse_intent', 'provider_filters')

    await user.click(screen.getByRole('button', { name: 'New chat' }))
    driver.answer({ ...REPLY_1, thread_id: THREAD_ID })

    expect(screen.queryByText('Example Therapy Pty Ltd')).toBeNull()
    expect(screen.queryByText('provider_filters')).toBeNull()
    expect(window.localStorage.getItem('ndis-provider-navigator-thread')).toBeNull()
  })

  it('honours reduced motion when scrolling to new steps', async () => {
    const scrollIntoView = vi.fn()
    Object.defineProperty(Element.prototype, 'scrollIntoView', {
      value: scrollIntoView,
      configurable: true,
      writable: true,
    })
    window.matchMedia = vi.fn().mockReturnValue({
      matches: true,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    })
    const user = userEvent.setup()
    const driver = drivenClient()
    render(<ChatPage client={driver.client} meta={META} />)
    const composer = screen.getByLabelText<HTMLTextAreaElement>(/your message/i)
    await user.type(composer, QUESTION)
    await user.keyboard('{Enter}')
    driver.step('parse_intent', 'provider_filters')

    expect(scrollIntoView).toHaveBeenCalledWith({ behavior: 'auto', block: 'end' })
  })
})
