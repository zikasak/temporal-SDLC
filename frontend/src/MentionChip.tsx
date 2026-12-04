import { useEffect, useId, useRef, useState } from "react";
import Markdown from "react-markdown";
import { isObject, readJson, failure } from "./api";
import { useBackdropClose } from "./backdrop";
import { markdownComponents, remarkPlugins } from "./markdown";
import { MentionIcon } from "./MentionPicker";
import { parseMentions, useMentionIndex, type MentionIndex, type MentionTarget } from "./mentions";

/** A user message of `session`'s conversation, its mentions of the session's files,
 * folders and skills shown as chips that open them; plain text without a session. */
export function UserMessage({ text, session }: { text: string; session?: string | null }) {
  const mentions = Boolean(session) && text.includes("@");
  const { state } = useMentionIndex(mentions ? session ?? undefined : undefined, mentions);
  const [open, setOpen] = useState<MentionTarget | null>(null);
  const index = state.status === "ready" ? state.index : null;
  return (
    <>
      <p className="turn-content">
        {parseMentions(text, index).map((segment, position) => (segment.target ? (
          <MentionChip key={position} text={segment.text} target={segment.target}
            onOpen={setOpen} />
        ) : segment.text))}
      </p>
      {open && index && session && (
        <MentionViewer session={session} index={index} target={open}
          onOpen={setOpen} onClose={() => setOpen(null)} />
      )}
    </>
  );
}

const kindLabels: Record<MentionTarget["kind"], string> = {
  file: "File", folder: "Folder", skill: "Skill",
};

function MentionChip({ text, target, onOpen }: {
  text: string;
  target: MentionTarget;
  onOpen: (target: MentionTarget) => void;
}) {
  return (
    <button type="button" className={`mention-chip mention-${target.kind}`}
      aria-label={`${kindLabels[target.kind]} ${target.value}`} title={text}
      onClick={() => onOpen(target)}>
      <MentionIcon kind={target.kind} />
      <span>{target.value}</span>
    </button>
  );
}

type FileView = { content: string; binary: boolean; truncated: boolean; size: number };
type SkillView = { description: string; source: string; content: string; files: string[] };
type Loaded =
  | { status: "loading" }
  | { status: "error"; message: string }
  | { status: "file"; view: FileView }
  | { status: "skill"; view: SkillView };

function fileView(value: unknown): FileView {
  if (!isObject(value) || typeof value.binary !== "boolean")
    throw new Error("The backend returned an unexpected file.");
  return {
    content: typeof value.content === "string" ? value.content : "",
    binary: value.binary,
    truncated: value.truncated === true,
    size: typeof value.size === "number" ? value.size : 0,
  };
}

function skillView(value: unknown): SkillView {
  if (!isObject(value) || typeof value.content !== "string" || !Array.isArray(value.files))
    throw new Error("The backend returned an unexpected skill.");
  return {
    description: typeof value.description === "string" ? value.description : "",
    source: typeof value.source === "string" ? value.source : "",
    content: value.content,
    files: value.files.filter((item): item is string => typeof item === "string"),
  };
}

/** A SKILL.md without its YAML frontmatter, whose name and description are shown
 * apart; Markdown would show it as a rule and a heading. */
function withoutFrontmatter(text: string): string {
  return text.replace(/^\uFEFF?---\r?\n[\s\S]*?\r?\n(?:---|\.\.\.)[ \t]*(?:\r?\n|$)/, "");
}

/** What a folder holds directly: its subfolders, then its files. */
function folderEntries(index: MentionIndex, folder: string): MentionTarget[] {
  const direct = (path: string) => {
    const rest = path.slice(folder.length);
    return path.startsWith(folder) && rest.length > 0 && !rest.slice(0, -1).includes("/");
  };
  return [
    ...index.folders.filter((path) => direct(path) && path.endsWith("/"))
      .map((value): MentionTarget => ({ kind: "folder", value })),
    ...index.files.filter((path) => direct(path) && !path.slice(folder.length).includes("/"))
      .map((value): MentionTarget => ({ kind: "file", value })),
  ];
}

/** A read-only view of a mentioned file at the checked-out commit, a folder's entries
 * (each opens in turn) or a skill's instructions and files. */
export function MentionViewer({ session, index, target, onOpen, onClose }: {
  session: string;
  index: MentionIndex;
  target: MentionTarget;
  onOpen: (target: MentionTarget) => void;
  onClose: () => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const title = useId();
  const backdrop = useBackdropClose(onClose);
  const [loaded, setLoaded] = useState<Loaded>({ status: "loading" });

  useEffect(() => {
    const element = dialog.current;
    if (!element || element.open) return;
    if (typeof element.showModal === "function") element.showModal();
    else element.setAttribute("open", "");
  }, []);

  useEffect(() => {
    if (target.kind === "folder") return;
    const controller = new AbortController();
    setLoaded({ status: "loading" });
    const base = `/api/mentions/${encodeURIComponent(session)}`;
    const url = target.kind === "file"
      ? `${base}/file?path=${encodeURIComponent(target.value)}`
      : `${base}/skills/${encodeURIComponent(target.value)}`;
    void (async () => {
      try {
        const body = await readJson(await fetch(url, { signal: controller.signal }));
        if (controller.signal.aborted) return;
        setLoaded(target.kind === "file"
          ? { status: "file", view: fileView(body) }
          : { status: "skill", view: skillView(body) });
      } catch (caught) {
        if (!controller.signal.aborted)
          setLoaded({ status: "error", message: failure(caught, "Could not open it.") });
      }
    })();
    return () => controller.abort();
  }, [session, target.kind, target.value]);

  const parent = target.kind === "skill" ? null
    : target.value.replace(/\/$/, "").replace(/[^/]*$/, "");

  let body;
  if (target.kind === "folder") {
    const entries = folderEntries(index, target.value);
    body = entries.length === 0 ? <p className="mention-viewer-note">This folder is empty.</p> : (
      <ul className="mention-folder-list">
        {entries.map((entry) => (
          <li key={entry.value}>
            <button type="button" className={`mention-entry mention-${entry.kind}`}
              onClick={() => onOpen(entry)}>
              <MentionIcon kind={entry.kind} />
              <span>{entry.value.slice(target.value.length)}</span>
            </button>
          </li>
        ))}
      </ul>
    );
  } else if (loaded.status === "loading") {
    body = <p className="mention-viewer-note" role="status">Opening…</p>;
  } else if (loaded.status === "error") {
    body = <p className="mention-viewer-note error-text" role="alert">{loaded.message}</p>;
  } else if (loaded.status === "file") {
    const { view } = loaded;
    body = view.binary ? (
      <p className="mention-viewer-note">This is a binary file ({view.size.toLocaleString()} bytes); it cannot be shown.</p>
    ) : (
      <>
        <pre className="mention-file-text"><code>{view.content}</code></pre>
        {view.truncated && (
          <p className="mention-viewer-note">Only the beginning of this file ({view.size.toLocaleString()} bytes) is shown.</p>
        )}
      </>
    );
  } else {
    const { view } = loaded;
    body = (
      <>
        <p className="mention-viewer-note">
          {view.source === "global" ? "Global skill" : "Repository skill"}: {view.description}
        </p>
        <div className="mention-skill-text turn-markdown">
          <Markdown remarkPlugins={remarkPlugins} components={markdownComponents}>
            {withoutFrontmatter(view.content)}
          </Markdown>
        </div>
        {view.files.length > 1 && (
          <>
            <h3 className="mention-viewer-subtitle">Files</h3>
            <ul className="mention-skill-files">
              {view.files.map((path) => <li key={path}><code>{path}</code></li>)}
            </ul>
          </>
        )}
      </>
    );
  }

  return (
    <dialog ref={dialog} className="details-dialog mention-viewer" aria-labelledby={title}
      onCancel={(event) => {
        event.preventDefault();
        onClose();
      }}
      // A press that starts and ends on the backdrop, outside the dialog's box, closes it.
      {...backdrop}>
      <div className="details-dialog-body">
        <div className="details-dialog-header">
          <h2 id={title} className="mention-viewer-title">
            <MentionIcon kind={target.kind} />
            <span>{target.value}</span>
          </h2>
          <button type="button" onClick={onClose}>Close</button>
        </div>
        {parent && index.folderSet.has(parent) && (
          <button type="button" className="mention-up" onClick={() => onOpen({ kind: "folder", value: parent })}>
            ↑ {parent}
          </button>
        )}
        {body}
        {index.commit && target.kind !== "skill" && (
          <p className="mention-viewer-commit">At commit <code>{index.commit.slice(0, 12)}</code></p>
        )}
      </div>
    </dialog>
  );
}
