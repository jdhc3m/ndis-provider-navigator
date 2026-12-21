import { useId, type KeyboardEvent, type Ref } from 'react'

interface ChatComposerProps {
  value: string
  onChange: (value: string) => void
  onSend: () => void
  /** A reply is in flight; the composer waits for it. */
  busy: boolean
  /** The thread is full; only "New chat" can continue. */
  disabled?: boolean
  examples: readonly string[]
  /** The example chips show only before the first message of a conversation. */
  showExamples: boolean
  ref?: Ref<HTMLTextAreaElement>
}

/** The docked chat composer: an icon send button, Enter sends and Shift+Enter adds a
 * line. Example chips fill the box before the first message. */
export function ChatComposer({
  value,
  onChange,
  onSend,
  busy,
  disabled = false,
  examples,
  showExamples,
  ref,
}: ChatComposerProps) {
  const inputId = useId()
  const hintId = useId()
  const trimmed = value.trim()
  const canSend = trimmed.length >= 3 && trimmed.length <= 500 && !busy && !disabled

  function handleKeyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (event.key !== 'Enter' || event.shiftKey || event.nativeEvent.isComposing) {
      return
    }
    event.preventDefault()
    if (canSend) {
      onSend()
    }
  }

  return (
    <section aria-labelledby={`${inputId}-heading`} className="flex flex-col gap-3">
      <h2 id={`${inputId}-heading`} className="sr-only">
        Send a message
      </h2>
      <form
        onSubmit={(event) => {
          event.preventDefault()
          if (canSend) {
            onSend()
          }
        }}
        className="flex flex-col gap-2"
      >
        <label htmlFor={inputId} className="sr-only">
          Your message
        </label>
        <div className="flex items-end gap-2 rounded-2xl border border-border bg-card p-2 shadow-sm transition-colors-fast focus-within:border-accent">
          <textarea
            id={inputId}
            name="message"
            rows={1}
            value={value}
            ref={ref}
            onChange={(event) => {
              onChange(event.target.value)
            }}
            onKeyDown={handleKeyDown}
            disabled={disabled}
            aria-describedby={hintId}
            maxLength={500}
            className="max-h-32 min-h-[2.75rem] flex-1 resize-none border-0 bg-transparent px-3 py-2.5 text-base text-foreground placeholder:text-muted-foreground focus:outline-none disabled:bg-transparent disabled:text-muted-foreground"
            placeholder="Ask about providers, prices or the NDIS pricing rules…"
          />
          <button
            type="submit"
            disabled={!canSend}
            aria-label={busy ? 'Sending…' : 'Send'}
            className="tap-target transition-colors-fast inline-flex shrink-0 cursor-pointer items-center justify-center rounded-full bg-accent text-on-accent hover:bg-primary disabled:cursor-not-allowed disabled:bg-muted disabled:text-muted-foreground"
          >
            <svg
              aria-hidden="true"
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              strokeWidth="2.5"
              strokeLinecap="round"
              strokeLinejoin="round"
              className="size-5"
            >
              <path d="M12 19V5M5 12l7-7 7 7" />
            </svg>
          </button>
        </div>
        <p id={hintId} className="px-1 text-xs text-muted-foreground">
          3 to 500 characters. Enter sends; Shift+Enter adds a line. Answers come from the public
          register, the support catalogue, the pricing rules document and quotes from
          providers&apos; own websites. The service never recommends a provider or makes funding
          decisions.
        </p>
      </form>
      {showExamples && (
        <div>
          <p className="mb-2 text-xs font-bold text-muted-foreground">Try an example</p>
          <ul className="flex flex-wrap gap-2">
            {examples.map((example) => (
              <li key={example}>
                <button
                  type="button"
                  onClick={() => {
                    onChange(example)
                  }}
                  className="tap-target transition-colors-fast cursor-pointer rounded-full border border-border bg-card px-4 py-2 text-left text-sm text-primary hover:border-accent hover:bg-accent-tint"
                >
                  {example}
                </button>
              </li>
            ))}
          </ul>
        </div>
      )}
    </section>
  )
}
