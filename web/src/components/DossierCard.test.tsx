import { act, render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { ChatPage } from './ChatPage'
import type { ChatOut, ChatStreamHandlers, NavigatorApi } from '../api/client'
import {
  DOSSIER,
  DOSSIER_ABR_NOT_CONFIGURED,
  DOSSIER_ABR_UNAVAILABLE,
  DOSSIER_AGENT,
  META,
  PENDING_PROVIDER,
  REPLY_DOSSIER,
  REPLY_DOSSIER_CACHED,
  REPLY_NOT_ON_REGISTER,
} from '../api/fixtures'

const LOOKUP = 'Tell me about Example Therapy Pty Ltd.'

/** A client whose stream is driven by the test, like ChatPage.test.tsx's driver, with
 * progress events and the refresh flag recorded. */
function drivenClient(overrides: Partial<NavigatorApi> = {}) {
  let handlers: ChatStreamHandlers | null = null
  let settle: (() => void) | null = null
  const calls: { message: string; threadId: string | null; refresh: boolean }[] = []
  const chatStream = (
    message: string,
    threadId: string | null,
    streamed: ChatStreamHandlers,
    refresh = false,
  ): Promise<void> => {
    calls.push({ message, threadId, refresh })
    handlers = streamed
    return new Promise<void>((resolve) => {
      settle = resolve
    })
  }
  const client: NavigatorApi = {
    meta: vi.fn(() => Promise.resolve(META)),
    ask: vi.fn(() => Promise.reject(new Error('not used'))),
    chat: vi.fn(() => Promise.reject(new Error('not used'))),
    resumeChat: vi.fn(() => Promise.reject(new Error('not used'))),
    getThread: vi.fn(() => Promise.reject(new Error('not used'))),
    chatStream,
    resumeChatStream: vi.fn(() => Promise.reject(new Error('not used'))),
    ...overrides,
  }
  return {
    client,
    calls,
    progress: (message: string) => {
      act(() => {
        handlers?.onProgress?.({ type: 'progress', message })
      })
    },
    answer: (reply: ChatOut) => {
      act(() => {
        handlers?.onAnswer({ ...reply, type: 'answer' })
      })
      act(() => {
        settle?.()
      })
    },
    needsInput: (reply: ChatOut) => {
      act(() => {
        handlers?.onNeedsInput({ ...reply, type: 'needs_input' })
      })
      act(() => {
        settle?.()
      })
    },
  }
}

async function sendLookup(user: ReturnType<typeof userEvent.setup>, client: NavigatorApi) {
  render(<ChatPage client={client} meta={META} />)
  const composer = screen.getByLabelText<HTMLTextAreaElement>(/your message/i)
  await user.type(composer, LOOKUP)
  await user.keyboard('{Enter}')
}

describe('the dossier card (ticket 22)', () => {
  beforeEach(() => {
    window.localStorage.clear()
  })
  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('renders every section of a fresh dossier, without the cached note', async () => {
    const user = userEvent.setup()
    const driver = drivenClient()
    await sendLookup(user, driver.client)
    driver.answer(REPLY_DOSSIER)
    expect(
      await screen.findByRole('article', { name: /Example Therapy Pty Ltd/ }),
    ).toBeInTheDocument()
    expect(screen.getByText('Who they are')).toBeInTheDocument()
    expect(screen.getByText('What their website says')).toBeInTheDocument()
    expect(screen.getByText('Price limits for those services')).toBeInTheDocument()
    expect(screen.getByText('Things to ask about')).toBeInTheDocument()
    expect(screen.getByText('How this was built')).toBeInTheDocument()
    // The caveat is always visible, not hidden in a disclosure.
    expect(screen.getByText(/services come from the provider's website/)).toBeInTheDocument()
    expect(screen.getByText(/193\.99/)).toBeInTheDocument()
    expect(screen.queryByText(/From cache/)).toBeNull()
  })

  it('shows the business register facts when the lookup answered', async () => {
    const user = userEvent.setup()
    const driver = drivenClient()
    await sendLookup(user, driver.client)
    driver.answer(REPLY_DOSSIER)
    const card = await screen.findByRole('article', { name: /Example Therapy Pty Ltd/ })
    const abr = within(card).getByRole('region', { name: 'Business register' })
    expect(within(abr).getByText('ABN status')).toBeInTheDocument()
    expect(within(abr).getByText('Active')).toBeInTheDocument()
    expect(within(abr).getByText('Entity name')).toBeInTheDocument()
    expect(within(abr).getByText('EXAMPLE THERAPY PTY LTD')).toBeInTheDocument()
    expect(within(abr).getByText('Entity type')).toBeInTheDocument()
    expect(within(abr).getByText('Australian Private Company')).toBeInTheDocument()
    expect(within(abr).getByText('GST registration')).toBeInTheDocument()
    expect(within(abr).getByText('Main business location')).toBeInTheDocument()
    expect(within(abr).getByText('QLD 4101')).toBeInTheDocument()
    // The business register is named as a source in the built section.
    const built = within(card).getByRole('region', { name: 'How this dossier was built' })
    expect(within(built).getByText(/the Australian Business Register/)).toBeInTheDocument()
  })

  it('says the business register is not configured in plain words', async () => {
    const user = userEvent.setup()
    const driver = drivenClient()
    await sendLookup(user, driver.client)
    driver.answer({ ...REPLY_DOSSIER, dossier: DOSSIER_ABR_NOT_CONFIGURED })
    const card = await screen.findByRole('article', { name: /Example Therapy Pty Ltd/ })
    const abr = within(card).getByRole('region', { name: 'Business register' })
    expect(within(abr).getByText(/lookup is not configured/)).toBeInTheDocument()
    expect(
      within(abr).getByText(/Everything else in this dossier is unaffected/),
    ).toBeInTheDocument()
    // The rest of the dossier is still shown.
    expect(within(card).getByText('Approved')).toBeInTheDocument()
    expect(within(card).getByText('Therapeutic Supports')).toBeInTheDocument()
  })

  it('says the business register could not be reached in plain words', async () => {
    const user = userEvent.setup()
    const driver = drivenClient()
    await sendLookup(user, driver.client)
    driver.answer({ ...REPLY_DOSSIER, dossier: DOSSIER_ABR_UNAVAILABLE })
    const card = await screen.findByRole('article', { name: /Example Therapy Pty Ltd/ })
    const abr = within(card).getByRole('region', { name: 'Business register' })
    expect(within(abr).getByText(/could not be reached/)).toBeInTheDocument()
    expect(
      within(abr).getByText(/Everything else in this dossier is unaffected/),
    ).toBeInTheDocument()
    expect(within(card).getByText('Approved')).toBeInTheDocument()
  })

  it('names the agent mode and lists each tool call, accepted or rejected', async () => {
    const user = userEvent.setup()
    const driver = drivenClient()
    await sendLookup(user, driver.client)
    driver.answer({ ...REPLY_DOSSIER, dossier: DOSSIER_AGENT })
    const card = await screen.findByRole('article', { name: /Example Therapy Pty Ltd/ })
    const built = within(card).getByRole('region', { name: 'How this dossier was built' })
    expect(within(built).getByText(/model-driven agent/)).toBeInTheDocument()
    const calls = within(built).getByRole('list', { name: 'Agent tool calls' })
    expect(within(calls).getAllByRole('listitem')).toHaveLength(5)
    expect(within(calls).getByText('get_register_facts')).toBeInTheDocument()
    expect(within(calls).getByText(/url=https:\/\/evil\.example\//)).toBeInTheDocument()
    expect(within(calls).getByText('rejected: url_not_allowed')).toBeInTheDocument()
    expect(within(calls).getAllByText('accepted')).toHaveLength(4)
  })

  it('shows the cached note when the resolve step served the cache', async () => {
    const user = userEvent.setup()
    const driver = drivenClient()
    await sendLookup(user, driver.client)
    driver.answer(REPLY_DOSSIER_CACHED)
    await screen.findByRole('article', { name: /Example Therapy Pty Ltd/ })
    expect(screen.getByText(/From cache, as of that date/)).toBeInTheDocument()
  })

  it('shows the limit the research stopped at', async () => {
    const user = userEvent.setup()
    const driver = drivenClient()
    await sendLookup(user, driver.client)
    driver.answer({ ...REPLY_DOSSIER, dossier: { ...DOSSIER, limits_hit: 'max_pages' } })
    await screen.findByRole('article', { name: /Example Therapy Pty Ltd/ })
    expect(screen.getByText(/stopped at its limit/)).toBeInTheDocument()
    expect(screen.getByText('max_pages')).toBeInTheDocument()
  })

  it('degrades to the no-website wording when nothing was verified', async () => {
    const user = userEvent.setup()
    const driver = drivenClient()
    await sendLookup(user, driver.client)
    driver.answer({
      ...REPLY_DOSSIER,
      dossier: {
        ...DOSSIER,
        findings: DOSSIER.findings.filter((finding) => finding.source === 'register'),
        flags: ['No website evidence was found for this provider.'],
        services: [],
        prices: [],
        caveat: null,
      },
    })
    await screen.findByRole('article', { name: /Example Therapy Pty Ltd/ })
    expect(screen.getByText(/No services could be verified/)).toBeInTheDocument()
    expect(screen.getByText('No website evidence was found for this provider.')).toBeInTheDocument()
    expect(screen.queryByText(/services come from the provider's website/)).toBeNull()
  })

  it('shows the not-on-register refusal instead of a card', async () => {
    const user = userEvent.setup()
    const driver = drivenClient()
    await sendLookup(user, driver.client)
    driver.answer(REPLY_NOT_ON_REGISTER)
    await screen.findByText(/No provider by that name or ABN was found/)
    expect(screen.queryByRole('article')).toBeNull()
  })

  it('the refresh button re-sends the lookup with the refresh flag', async () => {
    const user = userEvent.setup()
    const driver = drivenClient()
    await sendLookup(user, driver.client)
    driver.answer(REPLY_DOSSIER)
    const card = await screen.findByRole('article', { name: /Example Therapy Pty Ltd/ })
    await user.click(within(card).getByRole('button', { name: 'Refresh' }))
    expect(driver.calls[1]).toEqual({
      message: 'Tell me about Example Therapy Pty Ltd (ABN 11111111111).',
      threadId: REPLY_DOSSIER.thread_id,
      refresh: true,
    })
  })

  it('the provider card action sends the lookup as a chat message', async () => {
    const user = userEvent.setup()
    const driver = drivenClient()
    render(<ChatPage client={driver.client} meta={META} />)
    const composer = screen.getByLabelText<HTMLTextAreaElement>(/your message/i)
    await user.type(composer, 'providers in postcode 4101')
    await user.keyboard('{Enter}')
    driver.progress('pretend step')
    if (REPLY_DOSSIER.answer === null) {
      throw new Error('the dossier fixture carries no answer')
    }
    const searchAnswer: NonNullable<ChatOut['answer']> = {
      ...REPLY_DOSSIER.answer,
      question: 'providers in postcode 4101',
      intent: {
        provider_filters: {
          state: null,
          postcode: '4101',
          locality: null,
          group: null,
          status: null,
          brisbane_area: null,
        },
        price_query: null,
        rule_question: null,
        provider_lookup: null,
        decision_request: false,
        parse_rejections: [],
      },
      provider_total: 1,
      providers: [
        {
          abn: '11111111111',
          business_name: 'Example Therapy Pty Ltd',
          legal_name: 'Example Therapy Pty Ltd',
          head_office: { suburb: 'WEST END', state: 'QLD', postcode: '4101' },
          website: 'https://example.org/example-therapy',
          website_domain: 'example.org',
          registration_status: 'Approved',
          registration_expires_on: '2028-03-31',
          registration_groups: ['Therapeutic Supports'],
          brisbane_area: true,
          distance: null,
          services: [],
        },
      ],
    }
    driver.answer({
      ...REPLY_DOSSIER,
      answer: searchAnswer,
      dossier: null,
    })
    const card = await screen.findByRole('article', { name: /Example Therapy Pty Ltd/ })
    await user.click(within(card).getByRole('button', { name: /tell me about this provider/i }))
    expect(driver.calls[1]?.message).toBe(
      'Tell me about Example Therapy Pty Ltd (ABN 11111111111).',
    )
    expect(driver.calls[1]?.refresh).toBe(false)
  })

  it('the choose_provider buttons answer the paused lookup', async () => {
    const user = userEvent.setup()
    const driver = drivenClient()
    await sendLookup(user, driver.client)
    driver.needsInput({
      ...REPLY_DOSSIER,
      status: 'needs_input',
      answer: null,
      dossier: null,
      pending: PENDING_PROVIDER,
    })
    const group = await screen.findByRole('group', {
      name: /the providers the question could mean/i,
    })
    expect(
      within(group).getByRole('button', {
        name: 'Twin Support Services (22222222222) — WEST END, QLD',
      }),
    ).toBeInTheDocument()
  })

  it('progress notes render in the live list while the research runs', async () => {
    const user = userEvent.setup()
    const driver = drivenClient()
    await sendLookup(user, driver.client)
    const region = await screen.findByRole('status', { name: /working on your reply/i })
    driver.progress('Reading page 1 of 2: https://example.org/example-therapy')
    expect(within(region).getByText(/Reading page 1 of 2/)).toBeInTheDocument()
    driver.progress('Checking evidence (2 findings)')
    expect(within(region).getByText(/Checking evidence/)).toBeInTheDocument()
    driver.answer(REPLY_DOSSIER)
    expect(
      await screen.findByRole('article', { name: /Example Therapy Pty Ltd/ }),
    ).toBeInTheDocument()
    expect(screen.queryByRole('status', { name: /working on your reply/i })).toBeNull()
  })
})
