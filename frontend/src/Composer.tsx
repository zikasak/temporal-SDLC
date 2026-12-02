import { useEffect, useRef, type FormEvent, type ReactNode } from "react";

/** The answer area of an interview, at the bottom under the conversation. When a session
 * opens, the panel is scrolled to the interview, so that the conversation and the answer
 * area fill the window as a chat's do. */
export function ComposerSection({ labelledBy, session, children }: {
  labelledBy: string;
  /** The open session's ID; empty while none is open. */
  session: string;
  children: ReactNode;
}) {
  const section = useRef<HTMLElement>(null);
  useEffect(() => {
    const workspace = section.current?.parentElement;
    if (session && workspace) workspace.scrollIntoView({ block: "end" });
  }, [session]);
  return (
    <section ref={section} className="request-panel composer" aria-labelledby={labelledBy}>
      {children}
    </section>
  );
}

const MAX_MESSAGE_CHARS = 10000;

/** The message input at the bottom of an interview, under the questions it is asked.
 * Ctrl+Enter or ⌘+Enter sends, as the button does. */
export function Composer({ id, message, onChange, disabled, submitting, placeholder, sendLabel = "Send", onSubmit }: {
  id: string;
  message: string;
  onChange: (value: string) => void;
  disabled: boolean;
  submitting: boolean;
  placeholder: string;
  sendLabel?: string;
  onSubmit: (event: FormEvent<HTMLFormElement>) => void;
}) {
  const blocked = disabled || !message.trim();
  return (
    <form className="composer-input" onSubmit={(event) => {
      if (blocked) event.preventDefault();
      else onSubmit(event);
    }}>
      <label htmlFor={id} className="visually-hidden">Message</label>
      <textarea id={id} value={message} rows={2} maxLength={MAX_MESSAGE_CHARS} placeholder={placeholder}
        disabled={disabled} onChange={(event) => onChange(event.target.value)}
        onKeyDown={(event) => {
          if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) {
            event.preventDefault();
            event.currentTarget.form?.requestSubmit();
          }
        }} />
      <button className="run-button" type="submit" disabled={blocked}>
        <span>{submitting ? "Sending" : sendLabel}</span>
        {submitting ? <span className="spinner" aria-hidden="true" /> : (
          <svg viewBox="0 0 20 20" aria-hidden="true" focusable="false">
            <path d="M4.5 10h10m-4-4 4 4-4 4" />
          </svg>
        )}
      </button>
    </form>
  );
}

/** The interview's actions under its heading: finalizing, a new session and opening
 * another by its ID, the last two folded away while a session is open. */
export function ComposerActions({ open, actions, sessions }: {
  /** Whether the session actions start unfolded, as they do before a session is open. */
  open: boolean;
  actions?: ReactNode;
  sessions: ReactNode;
}) {
  return (
    <div className="composer-actions">
      {actions}
      <details className="composer-sessions" open={open || undefined}>
        <summary>Other sessions</summary>
        {sessions}
      </details>
    </div>
  );
}
