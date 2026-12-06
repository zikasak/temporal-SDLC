import {
  useEffect, useId, useLayoutEffect, useMemo, useRef, useState,
  type CSSProperties, type KeyboardEvent, type TextareaHTMLAttributes,
} from "react";
import {
  activeMention, formatMention, searchMentions, useMentionIndex, type MentionTarget,
} from "./mentions";

type TextareaProps = Omit<TextareaHTMLAttributes<HTMLTextAreaElement>, "value" | "onChange">;

const GAP = 6;
const MARGIN = 8;
const MAX_WIDTH = 560;
// Below this much room above the input, the list opens under it when there is more.
const MIN_ROOM = 180;

/** Where the list goes: fixed to the window beside the input, so that no scrolling
 * answer area clips it; above the input, which sits at the bottom of the window, unless
 * there is more room under it. */
function placement(input: HTMLElement): CSSProperties {
  const rect = input.getBoundingClientRect();
  const width = Math.min(MAX_WIDTH, rect.width, window.innerWidth - 2 * MARGIN);
  const left = Math.max(MARGIN, Math.min(rect.left, window.innerWidth - MARGIN - width));
  const above = rect.top - GAP - MARGIN;
  const below = window.innerHeight - rect.bottom - GAP - MARGIN;
  return above >= MIN_ROOM || above >= below
    ? { left, width, bottom: window.innerHeight - rect.top + GAP, maxHeight: above }
    : { left, width, top: rect.bottom + GAP, maxHeight: below };
}

/** A textarea where typing "@" picks a file, folder or skill of `mentionSession`'s
 * repository to mention; without a session it is a plain textarea. ↑/↓ move through the
 * matches, Enter or Tab insert one and Escape closes the list; Ctrl/⌘+Enter is left to
 * the form. */
export function MentionTextarea({ mentionSession, value, onValueChange, onKeyDown, ...props }: TextareaProps & {
  mentionSession?: string;
  value: string;
  onValueChange: (value: string) => void;
}) {
  const textarea = useRef<HTMLTextAreaElement>(null);
  const listId = useId();
  const [caret, setCaret] = useState<number | null>(null);
  // Where the caret goes once an inserted mention is rendered, with the text it belongs to.
  const placeCaret = useRef<{ value: string; position: number } | null>(null);
  const [dismissed, setDismissed] = useState<number | null>(null);
  const [active, setActive] = useState(0);
  const { state, load } = useMentionIndex(mentionSession);

  const token = mentionSession && caret !== null ? activeMention(value, caret) : null;
  const open = token !== null && dismissed !== token.start && !props.disabled;
  const query = open ? token.query : null;
  const results = useMemo<MentionTarget[]>(
    () => (query !== null && state.status === "ready" ? searchMentions(state.index, query) : []),
    [query, state],
  );

  const [place, setPlace] = useState<CSSProperties>({});
  useEffect(() => {
    if (open) load();
  }, [open, load]);
  useLayoutEffect(() => {
    if (!open) return;
    const update = () => {
      if (textarea.current) setPlace(placement(textarea.current));
    };
    update();
    window.addEventListener("resize", update);
    window.addEventListener("scroll", update, true);
    return () => {
      window.removeEventListener("resize", update);
      window.removeEventListener("scroll", update, true);
    };
  }, [open, value]);
  // Placed as the inserted mention is committed, before the next key reaches the textarea:
  // placing it later would move the caret back over text typed meanwhile.
  useLayoutEffect(() => {
    const pending = placeCaret.current;
    const element = textarea.current;
    if (!pending || pending.value !== value) return;
    placeCaret.current = null;
    if (!element) return;
    element.focus();
    element.setSelectionRange(pending.position, pending.position);
  }, [value]);
  useEffect(() => setActive(0), [query, results.length]);
  useEffect(() => {
    document.getElementById(`${listId}-${active}`)?.scrollIntoView({ block: "nearest" });
  }, [active, listId]);

  function track() {
    const element = textarea.current;
    setCaret(element && element === document.activeElement ? element.selectionStart : null);
  }

  function insert(target: MentionTarget) {
    if (!token || caret === null) return;
    const text = `${formatMention(target)} `;
    const next = value.slice(0, token.start) + text + value.slice(caret);
    const position = token.start + text.length;
    if (next === value) {
      textarea.current?.setSelectionRange(position, position);
    } else {
      placeCaret.current = { value: next, position };
    }
    onValueChange(next);
    setCaret(position);
  }

  function keyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (open && !event.ctrlKey && !event.metaKey && !event.altKey) {
      if (event.key === "Escape") {
        event.preventDefault();
        event.stopPropagation();
        setDismissed(token!.start);
        return;
      }
      if (results.length > 0) {
        if (event.key === "ArrowDown" || event.key === "ArrowUp") {
          event.preventDefault();
          const step = event.key === "ArrowDown" ? 1 : -1;
          setActive((active + step + results.length) % results.length);
          return;
        }
        if ((event.key === "Enter" && !event.shiftKey) || (event.key === "Tab" && !event.shiftKey)) {
          event.preventDefault();
          insert(results[active]);
          return;
        }
      }
    }
    onKeyDown?.(event);
  }

  let notice = "";
  if (open) {
    if (state.status === "idle" || state.status === "loading") notice = "Listing the repository's files…";
    else if (state.status === "not-ready") notice = "Repository files are not available yet.";
    else if (state.status === "error") notice = state.message;
    else if (results.length === 0) notice = "Nothing matches.";
  }

  return (
    <div className="mention-field">
      <textarea {...props} ref={textarea} value={value}
        aria-autocomplete={mentionSession ? "list" : undefined}
        aria-controls={open ? listId : undefined}
        aria-activedescendant={open && results.length > 0 ? `${listId}-${active}` : undefined}
        onChange={(event) => {
          onValueChange(event.target.value);
          setCaret(event.target.selectionStart);
          if (dismissed !== null && !event.target.value.slice(dismissed).startsWith("@")) setDismissed(null);
        }}
        onKeyDown={keyDown}
        onSelect={track} onFocus={track}
        onBlur={() => setCaret(null)} />
      {open && (
        <div className="mention-popup" style={place}>
          {results.length > 0 && (
            <ul id={listId} role="listbox" aria-label="Mention a file, folder or skill"
              className="mention-list">
              {results.map((item, index) => (
                <li key={`${item.kind}:${item.value}`} id={`${listId}-${index}`} role="option"
                  aria-selected={index === active}
                  className={`mention-option mention-${item.kind}`}
                  // Keeps the focus, and so the caret, in the textarea.
                  onMouseDown={(event) => event.preventDefault()}
                  onMouseEnter={() => setActive(index)}
                  onClick={() => insert(item)}>
                  <MentionIcon kind={item.kind} />
                  <span className="mention-option-value">{item.value}</span>
                  {item.kind === "skill" && (
                    <span className="mention-option-detail">
                      {item.source === "global" ? "Global skill" : "Repository skill"}
                    </span>
                  )}
                </li>
              ))}
            </ul>
          )}
          {notice && <p className="mention-notice" role="status">{notice}</p>}
          {state.status === "ready" && state.index.truncated && (
            <p className="mention-notice">Only the first {state.index.files.length.toLocaleString()} files can be mentioned.</p>
          )}
        </div>
      )}
    </div>
  );
}

/** The mark of a file, folder or skill in the picker and on a chip. */
export function MentionIcon({ kind }: { kind: MentionTarget["kind"] }) {
  return (
    <svg className="mention-icon" viewBox="0 0 16 16" aria-hidden="true" focusable="false">
      {kind === "file" && <path d="M4 1.5h5l3 3v10H4zM9 1.5v3h3" />}
      {kind === "folder" && <path d="M1.5 3.5h4.5l1.5 1.5h7v8.5h-13z" />}
      {kind === "skill" && <path d="M8 1.5l1.9 4 4.3.5-3.2 3 .9 4.3L8 11.2l-3.9 2.1.9-4.3-3.2-3 4.3-.5z" />}
    </svg>
  );
}
