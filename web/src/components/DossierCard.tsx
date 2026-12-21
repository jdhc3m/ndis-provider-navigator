import { Fragment } from 'react'

import type { DossierOut, FindingOut, ToolCallOut } from '../api/client'
import { formatAbn, formatDate, formatMoney } from '../format'
import { Chip } from './Chip'
import { Disclosure } from './Disclosure'

interface DossierCardProps {
  dossier: DossierOut
  /** True when the research run served a fresh findings cache instead of re-running
   * (the resolve step's own summary says so). */
  cached: boolean
  busy: boolean
  onRefresh: () => void
}

/** The business-register finding kinds the card names, in the order the rows display. */
const ABR_FIELD_LABEL: Record<string, string> = {
  abn_status: 'ABN status',
  abn_status_effective_from: 'Status effective from',
  entity_name: 'Entity name',
  entity_type: 'Entity type',
  gst_registration: 'GST registration',
  main_business_location: 'Main business location',
}

/** One researched provider, in the order the ticket fixes: who they are (the register
 * rows), what the business register says (ticket 23, only when that source answered),
 * what their website says (service claims with their verbatim quotes), the
 * catalogue limits for those services, the things to ask about (the neutral flags), and
 * how this was built (sources, dates, cached note, limits hit). The services caveat is
 * always visible whenever there are website-described services. */
export function DossierCard({ dossier, cached, busy, onRefresh }: DossierCardProps) {
  const outlets = dossier.findings.filter((finding) => finding.kind === 'outlet')
  const groups = dossier.findings.filter((finding) => finding.kind === 'registration_group')
  const abr = dossier.findings.filter((finding) => finding.source === 'abr')
  const website = dossier.findings.filter(
    (finding) => finding.source === 'website' && finding.kind === 'service',
  )
  const register = dossier.findings.filter((finding) => finding.source === 'register')
  const catalogue = dossier.findings.filter((finding) => finding.source === 'catalogue')
  return (
    <article
      aria-labelledby={`dossier-${dossier.abn}`}
      className="flex flex-col gap-5 rounded-lg border border-border bg-card p-5 shadow-sm"
    >
      <header className="flex flex-wrap items-start justify-between gap-2">
        <div className="flex flex-col gap-1">
          <h2 id={`dossier-${dossier.abn}`} className="text-lg font-bold text-primary">
            {dossier.business_name}
          </h2>
          <p className="text-sm text-muted-foreground">
            ABN <span className="font-mono">{formatAbn(dossier.abn)}</span>
          </p>
        </div>
        <button
          type="button"
          disabled={busy}
          onClick={onRefresh}
          className="tap-target transition-colors-fast cursor-pointer rounded-md border-2 border-primary bg-card px-4 font-bold text-primary hover:bg-muted disabled:cursor-not-allowed disabled:opacity-50"
        >
          Refresh
        </button>
      </header>

      <section aria-label="Who they are" className="flex flex-col gap-2">
        <h3 className="text-sm font-bold text-foreground">Who they are</h3>
        <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-sm">
          <dt className="text-muted-foreground">Registration</dt>
          <dd>{dossier.registration_status}</dd>
          <dt className="text-muted-foreground">Registration expires</dt>
          <dd>{formatDate(dossier.registration_expires_on)}</dd>
          <dt className="text-muted-foreground">Registration groups</dt>
          <dd>
            {groups.length > 0 ? groups.map((group) => group.value).join(', ') : 'none listed'}
          </dd>
          <dt className="text-muted-foreground">Outlet locations</dt>
          <dd>
            {outlets.length > 0 ? outlets.map((outlet) => outlet.value).join(' · ') : 'none listed'}
          </dd>
        </dl>
      </section>

      {abr.length > 0 && (
        <section aria-label="Business register" className="flex flex-col gap-2">
          <h3 className="text-sm font-bold text-foreground">Business register</h3>
          <BusinessRegister findings={abr} />
        </section>
      )}

      <section aria-label="What their website says" className="flex flex-col gap-2">
        <h3 className="text-sm font-bold text-foreground">What their website says</h3>
        {website.length === 0 ? (
          <p className="text-sm text-muted-foreground">
            No services could be verified from this provider's website.
          </p>
        ) : (
          <ul className="flex flex-col gap-2">
            {website.map((finding) => (
              <li key={`${finding.kind}-${finding.value}-${finding.url ?? ''}`}>
                <WebsiteClaim finding={finding} />
              </li>
            ))}
          </ul>
        )}
        {dossier.caveat !== null && (
          <p className="text-sm text-warning" role="status">
            {dossier.caveat}
          </p>
        )}
      </section>

      <section aria-label="Price limits for those services" className="flex flex-col gap-2">
        <h3 className="text-sm font-bold text-foreground">Price limits for those services</h3>
        {dossier.prices.length === 0 ? (
          <p className="text-sm text-muted-foreground">No service matched the support catalogue.</p>
        ) : (
          <ul className="flex flex-col gap-3">
            {dossier.prices.map((group) => (
              <li key={group.service} className="flex flex-col gap-1 rounded-md bg-background p-3">
                <div className="flex flex-wrap items-baseline justify-between gap-x-3">
                  <p className="text-sm font-bold">{group.label}</p>
                  <Chip tone="success">from support catalogue — not generated</Chip>
                </div>
                <p className="text-xs text-muted-foreground">
                  {group.items.length} of {group.total} support items matching{' '}
                  <span className="font-bold text-foreground">&ldquo;{group.phrase}&rdquo;</span>
                </p>
                <ul className="flex flex-col gap-1 text-sm">
                  {group.items.map((item) => (
                    <li key={item.item_number} className="flex flex-wrap justify-between gap-x-3">
                      <span className="min-w-0">{item.name}</span>
                      <span className="font-bold text-primary">
                        {item.limits.national === null
                          ? 'no limit published'
                          : `${formatMoney(item.limits.national)} ${item.unit}`}
                      </span>
                    </li>
                  ))}
                </ul>
              </li>
            ))}
          </ul>
        )}
      </section>

      <section aria-label="Things to ask about" className="flex flex-col gap-2">
        <h3 className="text-sm font-bold text-foreground">Things to ask about</h3>
        {dossier.flags.length === 0 ? (
          <p className="text-sm text-muted-foreground">
            Nothing flagged: the register facts and the website agree.
          </p>
        ) : (
          <ul className="flex flex-col gap-1">
            {dossier.flags.map((flag) => (
              <li key={flag} className="flex items-baseline gap-2 text-sm">
                <span aria-hidden="true" className="text-warning">
                  •
                </span>
                <span className="text-foreground">{flag}</span>
              </li>
            ))}
          </ul>
        )}
      </section>

      <section aria-label="How this dossier was built" className="flex flex-col gap-1 text-sm">
        <h3 className="text-sm font-bold text-foreground">How this was built</h3>
        <p className="text-muted-foreground">
          {register.length} register facts, {website.length} website claims and {catalogue.length}{' '}
          catalogue items
          {abr.some((finding) => finding.kind in ABR_FIELD_LABEL) &&
            `, ${abr.length} business-register facts from the Australian Business Register`}
          , observed {formatDate(dossier.observed_at)}.
          {cached && ' From cache, as of that date — the refresh button re-runs the research.'}
        </p>
        <p className="text-muted-foreground">
          Built by the{' '}
          {dossier.mode === 'agent'
            ? 'model-driven agent: the model chose each tool call below'
            : 'fixed workflow: code chose every step'}
          .
        </p>
        {dossier.tool_calls.length > 0 && <ToolCalls calls={dossier.tool_calls} />}
        {dossier.limits_hit !== null && (
          <p className="text-warning">
            The research stopped at its limit (
            <span className="font-mono">{dossier.limits_hit}</span>
            ), so it may have missed pages.
          </p>
        )}
      </section>
    </article>
  )
}

function ToolCalls({ calls }: { calls: ToolCallOut[] }) {
  return (
    <ol aria-label="Agent tool calls" className="flex flex-col gap-1">
      {calls.map((call, index) => (
        <li
          key={`${call.tool}-${index}`}
          className="flex flex-wrap items-baseline gap-x-2 gap-y-1 text-xs text-muted-foreground"
        >
          <span className="font-mono font-bold text-foreground">{call.tool}</span>
          {call.arguments !== '' && <span className="break-all">{call.arguments}</span>}
          <Chip tone={call.accepted ? 'success' : 'warning'}>
            {call.accepted ? 'accepted' : `rejected: ${call.reason ?? 'unknown'}`}
          </Chip>
          <span>{call.milliseconds} ms</span>
        </li>
      ))}
    </ol>
  )
}

function BusinessRegister({ findings }: { findings: FindingOut[] }) {
  if (findings.some((finding) => finding.kind === 'abr_not_configured')) {
    return (
      <p className="text-sm text-muted-foreground">
        The business register lookup is not configured, so its facts were not gathered. Everything
        else in this dossier is unaffected.
      </p>
    )
  }
  if (findings.some((finding) => finding.kind === 'abr_unavailable')) {
    return (
      <p className="text-sm text-muted-foreground">
        The business register could not be reached, so its facts were not gathered. Everything else
        in this dossier is unaffected.
      </p>
    )
  }
  const facts = findings.filter((finding) => finding.kind in ABR_FIELD_LABEL)
  return (
    <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-sm">
      {facts.map((finding) => (
        <Fragment key={finding.kind}>
          <dt className="text-muted-foreground">{ABR_FIELD_LABEL[finding.kind]}</dt>
          <dd>{finding.value}</dd>
        </Fragment>
      ))}
    </dl>
  )
}

function WebsiteClaim({ finding }: { finding: FindingOut }) {
  return (
    <Disclosure
      size="sm"
      summary={
        <>
          <span className="text-foreground">{finding.value}</span>{' '}
          <span className="ml-1 font-normal text-muted-foreground">quote</span>
        </>
      }
    >
      <figure className="rounded-md border-l-4 border-accent bg-background p-3 text-sm">
        <blockquote className="text-foreground">&ldquo;{finding.quote}&rdquo;</blockquote>
        <figcaption className="mt-2 flex flex-wrap gap-x-3 gap-y-1 text-xs text-muted-foreground">
          <a
            href={finding.url ?? '#'}
            target="_blank"
            rel="noopener noreferrer"
            className="inline-flex min-h-[1.5rem] items-center break-all text-accent underline"
          >
            {finding.url}
            <span className="sr-only"> (opens in a new tab)</span>
          </a>
          <span>observed {formatDate(finding.observed_at)}</span>
        </figcaption>
      </figure>
    </Disclosure>
  )
}
