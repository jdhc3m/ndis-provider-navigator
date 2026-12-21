interface AssistantAvatarProps {
  /** The greeting icon gently floats/pulses; the global reduced-motion rule disables it. */
  animated?: boolean
  className?: string
}

/** The assistant's chat-bubble icon (inline SVG — no emoji, tokens for colour). */
export function AssistantAvatar({ animated = false, className = '' }: AssistantAvatarProps) {
  return (
    <span
      aria-hidden="true"
      className={`relative inline-flex size-10 shrink-0 items-center justify-center rounded-full bg-accent-tint text-accent ${className}`}
    >
      {animated && (
        <span className="assistant-avatar-ring pointer-events-none absolute inset-0 rounded-full border-2 border-accent" />
      )}
      <svg
        viewBox="0 0 24 24"
        fill="none"
        stroke="currentColor"
        strokeWidth="2"
        strokeLinecap="round"
        strokeLinejoin="round"
        className={animated ? 'assistant-avatar-float size-5' : 'size-5'}
      >
        <path d="M21 11.5a8.5 8.5 0 0 1-8.5 8.5H5l-3 2.5V11.5a8.5 8.5 0 0 1 8.5-8.5h1.5a8.5 8.5 0 0 1 8.5 8.5Z" />
        <path d="M8 11.5h.01M12 11.5h.01M16 11.5h.01" strokeWidth="2.5" />
      </svg>
    </span>
  )
}
