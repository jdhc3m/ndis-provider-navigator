import type { AskOut, ChatOut, DossierOut, FindingOut, ServicePriceGroupOut } from '../client'
import { THREAD_ID } from './chat'

/** The dossier of a provider-lookup turn (ticket 22): fictitious fixture data, in the
 * section order the card shows — register facts, website claims with verbatim quotes,
 * catalogue price groups, neutral flags, business-register facts (ticket 23). */
export const DOSSIER: DossierOut = {
  abn: '11111111111',
  business_name: 'Example Therapy Pty Ltd',
  registration_status: 'Approved',
  registration_expires_on: '2028-03-31',
  findings: [
    finding('register', 'status', 'Approved'),
    finding('register', 'expiry', '2028-03-31'),
    finding('register', 'registration_group', 'Therapeutic Supports'),
    finding('register', 'outlet', '1 Example St, WEST END, QLD, 4101, AU'),
    websiteFinding(
      'occupational_therapy',
      'We provide occupational therapy for NDIS participants every day.',
      'https://example.org/example-therapy',
    ),
    websiteFinding(
      'speech_therapy',
      'Our speech pathologists support children and adults.',
      'https://example.org/example-therapy/services',
    ),
    finding('catalogue', 'support_item', '15_056_0128_1_3'),
    finding('abr', 'abn_status', 'Active'),
    finding('abr', 'abn_status_effective_from', '2000-07-01'),
    finding('abr', 'entity_name', 'EXAMPLE THERAPY PTY LTD'),
    finding('abr', 'entity_type', 'Australian Private Company'),
    finding('abr', 'gst_registration', '2000-07-01'),
    finding('abr', 'main_business_location', 'QLD 4101'),
  ],
  flags: [
    'The website describes occupational_therapy. The register does not list a matching registration group for this ABN. Registration is not required for every participant, so this is something to ask the provider about, not a finding of wrongdoing.',
  ],
  services: ['occupational_therapy', 'speech_therapy'],
  prices: [
    {
      service: 'occupational_therapy',
      label: 'Occupational therapy',
      phrase: 'occupational therapy',
      total: 2,
      items: [
        {
          item_number: '15_056_0128_1_3',
          name: 'Occupational Therapy: Standard',
          unit: 'hour',
          quotable: false,
          legacy: false,
          limits: { national: '193.99', remote: '260.58', very_remote: '286.65' },
        },
      ],
    },
  ],
  caveat: "the register does not record profession; services come from the provider's website",
  limits_hit: null,
  observed_at: '2026-12-14',
  mode: 'fixed',
  tool_calls: [],
}

function finding(source: string, kind: string, value: string): FindingOut {
  return { source, kind, value, quote: null, url: null, observed_at: '2026-12-14' }
}

function websiteFinding(value: string, quote: string, url: string): FindingOut {
  return {
    source: 'website',
    kind: 'service',
    value,
    quote,
    url,
    observed_at: '2026-12-14',
  }
}

/** An agent-mode dossier: the same facts, with the tool calls the model chose listed in
 * "How this was built" (ticket 24). */
export const DOSSIER_AGENT: DossierOut = {
  ...DOSSIER,
  mode: 'agent',
  tool_calls: [
    { tool: 'get_register_facts', arguments: '', accepted: true, reason: null, milliseconds: 4 },
    { tool: 'list_site_pages', arguments: '', accepted: true, reason: null, milliseconds: 2 },
    {
      tool: 'read_page_services',
      arguments: 'url=https://example.org/example-therapy',
      accepted: true,
      reason: null,
      milliseconds: 812,
    },
    {
      tool: 'read_page_services',
      arguments: 'url=https://evil.example/',
      accepted: false,
      reason: 'url_not_allowed',
      milliseconds: 0,
    },
    {
      tool: 'get_price_limits',
      arguments: 'service=occupational_therapy',
      accepted: true,
      reason: null,
      milliseconds: 6,
    },
  ],
}

/** The price group the card shows when the research hit its page limit: fewer matched
 * items than the catalogue holds. */
export const DOSSIER_LIMIT_HIT: DossierOut = {
  ...DOSSIER,
  flags: [...DOSSIER.flags],
  findings: [...DOSSIER.findings],
  services: [...DOSSIER.services],
  prices: DOSSIER.prices.map((group) => priceGroupLimited(group)),
  limits_hit: 'max_pages',
}

function priceGroupLimited(group: ServicePriceGroupOut): ServicePriceGroupOut {
  return { ...group, items: group.items.slice(0, 1), total: 4 }
}

/** The dossier when the provider has no website: no website claims, the no-evidence
 * flag, no caveat and no prices. */
export const DOSSIER_NO_WEBSITE: DossierOut = {
  ...DOSSIER,
  findings: DOSSIER.findings.filter((finding) => finding.source === 'register'),
  flags: ['No website evidence was found for this provider.'],
  services: [],
  prices: [],
  caveat: null,
}

/** The same dossier with no ABN Lookup GUID configured: one not-configured marker. */
export const DOSSIER_ABR_NOT_CONFIGURED: DossierOut = {
  ...DOSSIER,
  findings: [
    ...DOSSIER.findings.filter((finding) => finding.source !== 'abr'),
    finding('abr', 'abr_not_configured', ''),
  ],
}

/** The same dossier when the business register could not be reached: one unavailable marker. */
export const DOSSIER_ABR_UNAVAILABLE: DossierOut = {
  ...DOSSIER,
  findings: [
    ...DOSSIER.findings.filter((finding) => finding.source !== 'abr'),
    finding('abr', 'abr_unavailable', ''),
  ],
}

/** The answer of a lookup turn: the research steps, no executed sections. */
export const DOSSIER_ANSWER: AskOut = {
  question: 'Tell me about Example Therapy Pty Ltd.',
  refused: false,
  reason: null,
  explanation: null,
  intent: {
    provider_filters: null,
    price_query: null,
    rule_question: null,
    provider_lookup: { name: 'Example Therapy Pty Ltd', abn: null },
    decision_request: false,
    parse_rejections: [],
  },
  locality: null,
  providers: [],
  provider_total: 0,
  distance_origin: null,
  price: null,
  price_error: null,
  service_prices: null,
  rule: null,
  caveat: null,
  steps: [
    step('intent_parse', 'provider_lookup', 120),
    step('resolve_provider', 'resolved ABN 11111111111', 40),
    step('register_facts', '6 register findings', 12),
    step('list_pages', '1 stored pages', 8),
    step('extract_page', '2 website findings', 900),
    step('assess', 'stop (enough)', 4),
    step('price_context', '1 priced services, 1 catalogue items', 15),
    step('cross_check', '9 findings, 1 flags', 6),
    step('save_findings', 'saved 9', 5),
    step('compose_dossier', '1 flags, 1 priced services', 3),
  ],
}

/** The reply a lookup turn returns: the answer carries the research steps, the dossier
 * rides beside it. */
export const REPLY_DOSSIER: ChatOut = {
  thread_id: THREAD_ID,
  status: 'answered',
  standalone_question: 'Tell me about Example Therapy Pty Ltd.',
  rewritten: false,
  rewrite_reason: null,
  answer: DOSSIER_ANSWER,
  dossier: DOSSIER,
  pending: null,
}

/** The cached second request: the same answer, but the resolve step served the cache. */
export const REPLY_DOSSIER_CACHED: ChatOut = {
  ...REPLY_DOSSIER,
  answer: {
    ...DOSSIER_ANSWER,
    steps: DOSSIER_ANSWER.steps.map((answerStep) =>
      answerStep.kind === 'resolve_provider'
        ? { ...answerStep, output_summary: 'cached: 9 findings' }
        : answerStep,
    ),
  },
}

function step(kind: string, output_summary: string, ms: number) {
  return {
    kind,
    input_summary: 'input',
    output_summary,
    ms,
    input_tokens: kind === 'intent_parse' || kind === 'extract_page' ? 120 : null,
    output_tokens: kind === 'intent_parse' || kind === 'extract_page' ? 40 : null,
    cost_usd: kind === 'intent_parse' || kind === 'extract_page' ? 0.00024 : null,
  }
}

/** The pending question of an ambiguous provider name: one option per register match,
 * the label carrying the business name, suburb, state and ABN. */
export const PENDING_PROVIDER = {
  kind: 'choose_provider',
  question: 'Which provider do you mean?',
  options: [
    { id: '22222222222', label: 'Twin Support Services (22222222222) — WEST END, QLD' },
    { id: '33333333333', label: 'Twin Support Services (33333333333) — BRISBANE, QLD' },
  ],
  reason: null,
}

/** The reply of a lookup turn that paused on the ambiguous name. */
export const REPLY_PROVIDER_PENDING: ChatOut = {
  thread_id: THREAD_ID,
  status: 'needs_input',
  standalone_question: 'Tell me about Twin Support Services.',
  rewritten: false,
  rewrite_reason: null,
  answer: null,
  dossier: null,
  pending: PENDING_PROVIDER,
}

/** The reply when the lookup names no register provider. */
export const REPLY_NOT_ON_REGISTER: ChatOut = {
  thread_id: THREAD_ID,
  status: 'answered',
  standalone_question: 'Tell me about Nowhere Care.',
  rewritten: false,
  rewrite_reason: null,
  answer: {
    question: 'Tell me about Nowhere Care.',
    refused: true,
    reason: 'not_on_register',
    explanation:
      'No provider by that name or ABN was found on the NDIS provider register this system reads, so there is nothing to research. Check the spelling, or search for providers by place or service instead.',
    intent: {
      provider_filters: null,
      price_query: null,
      rule_question: null,
      provider_lookup: { name: 'Nowhere Care', abn: null },
      decision_request: false,
      parse_rejections: [],
    },
    locality: null,
    providers: [],
    provider_total: 0,
    distance_origin: null,
    price: null,
    price_error: null,
    service_prices: null,
    rule: null,
    caveat: null,
    steps: [
      step('intent_parse', 'provider_lookup', 120),
      step('resolve_provider', 'not on register', 30),
    ],
  },
  dossier: null,
  pending: null,
}
