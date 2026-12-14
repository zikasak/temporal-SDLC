import { useCallback, useEffect, useRef, useState } from "react";
import { failure, isObject, readJson, requestId as responseRequestId } from "./api";

/** A requirements session started from a chat branch, or a fork of one. */
export type RequirementsLink = { session_id: string; task_flow_id: string | null };

/** Whether a chat branch can start a requirements interview, and the session it started. */
export type RequirementsStart = {
  available: boolean;
  unavailable_reason: "no_repository" | "session_started" | null;
  session: RequirementsLink | null;
  forks: RequirementsLink[];
};

export type PreparedKind = "new_service" | "api_change" | "bugfix" | "maintenance" | "docs";
export type PreparedCategory = "functional" | "non_functional" | "technical";
export type PreparedPriority = "must" | "should" | "could";

export type PreparedRequirement = {
  title: string;
  description: string;
  category: PreparedCategory;
  priority: PreparedPriority;
};

/** What the LLM prepared from a chat branch, as the preview shows and edits it. */
export type Prepared = {
  task: string;
  kind: PreparedKind;
  requirements: PreparedRequirement[];
};

const kinds: [PreparedKind, string][] = [
  ["new_service", "New service"],
  ["api_change", "API change"],
  ["bugfix", "Bugfix or other behaviour change without API change"],
  ["maintenance", "Maintenance: tests, refactoring, CI or dependencies"],
  ["docs", "Documentation only"],
];
const categories: [PreparedCategory, string][] = [
  ["functional", "Functional"],
  ["non_functional", "Non-functional"],
  ["technical", "Technical"],
];
const priorities: PreparedPriority[] = ["must", "should", "could"];

const MAX_TASK = 10000;
const MAX_TITLE = 300;
const MAX_DESCRIPTION = 10000;
const MAX_REQUIREMENTS = 200;
const POLL_MS = 2000;

/** The slash command in a chat's message box that starts the preparation. */
export const REQUIREMENTS_COMMAND = "/requirements";

export function isRequirementsCommand(message: string) {
  return message.trim().toLowerCase() === REQUIREMENTS_COMMAND;
}

function link(value: unknown): RequirementsLink | null {
  if (!isObject(value) || typeof value.session_id !== "string") return null;
  return {
    session_id: value.session_id,
    task_flow_id: typeof value.task_flow_id === "string" ? value.task_flow_id : null,
  };
}

/** Reads a request's `requirements_start`; null when the backend sent none. */
export function requirementsStart(value: unknown): RequirementsStart | null {
  if (!isObject(value) || typeof value.available !== "boolean") return null;
  const reason = value.unavailable_reason;
  return {
    available: value.available,
    unavailable_reason: reason === "no_repository" || reason === "session_started" ? reason : null,
    session: link(value.session),
    forks: Array.isArray(value.forks)
      ? value.forks.map(link).filter((item): item is RequirementsLink => item !== null)
      : [],
  };
}

function preparedRequirement(value: unknown): PreparedRequirement | null {
  if (
    !isObject(value) ||
    typeof value.title !== "string" ||
    typeof value.description !== "string" ||
    !categories.some(([category]) => category === value.category) ||
    !priorities.includes(value.priority as PreparedPriority)
  ) {
    return null;
  }
  return {
    title: value.title,
    description: value.description,
    category: value.category as PreparedCategory,
    priority: value.priority as PreparedPriority,
  };
}

function prepared(value: unknown): Prepared | null {
  if (
    !isObject(value) ||
    typeof value.task !== "string" ||
    !kinds.some(([kind]) => kind === value.kind) ||
    !Array.isArray(value.requirements)
  ) {
    return null;
  }
  return {
    task: value.task,
    kind: value.kind as PreparedKind,
    requirements: value.requirements
      .map(preparedRequirement)
      .filter((item): item is PreparedRequirement => item !== null),
  };
}

/** The search part of the URL that shows a requirements session. */
export function requirementsSessionLink(sessionId: string) {
  return `?mode=requirements&session_id=${encodeURIComponent(sessionId)}`;
}

/** The search part of the URL that shows a chat at one of its requests. */
export function chatLink(requestId: string) {
  return `?mode=chat&request_id=${encodeURIComponent(requestId)}`;
}

/** Open another view in place, as a link between views does. */
function open(search: string) {
  const url = new URL(search, window.location.href);
  url.pathname = "/";
  window.history.pushState(null, "", url);
  window.dispatchEvent(new PopStateEvent("popstate"));
}

export type Preparation =
  | { kind: "idle" }
  // Starting the preparation or waiting for the LLM; `id` is the preparation request.
  | { kind: "running"; id: string | null }
  | { kind: "failed"; id: string | null; message: string }
  | { kind: "preview"; id: string; prepared: Prepared; starting: boolean; error: string };

/** The preparation of a requirements interview from the chat branch whose latest request is
 * `chatRequestId`: starting it, following it, the preview and starting the session. Nothing
 * is stored while the preview is open, so cancelling it needs no call. */
export function useRequirementsPreparation(chatRequestId: string | null) {
  const [state, setState] = useState<Preparation>({ kind: "idle" });
  const current = useRef(chatRequestId);
  current.current = chatRequestId;

  // Another branch or request: whatever was prepared belongs to the one before.
  useEffect(() => {
    setState({ kind: "idle" });
  }, [chatRequestId]);

  const runningId = state.kind === "running" ? state.id : null;
  useEffect(() => {
    if (!runningId) return;
    const controller = new AbortController();
    let timer: number | undefined;
    async function poll() {
      try {
        const response = await fetch(`/api/llm/requests/${encodeURIComponent(runningId!)}`, {
          signal: controller.signal,
        });
        const body = await readJson(response);
        if (controller.signal.aborted) return;
        const status = isObject(body) ? body.status : null;
        if (status === "completed") {
          const result = isObject(body) ? prepared(body.prepared) : null;
          setState(result
            ? { kind: "preview", id: runningId!, prepared: result, starting: false, error: "" }
            : { kind: "failed", id: runningId!, message: "The requirements could not be prepared." });
        } else if (status === "running") {
          timer = window.setTimeout(poll, POLL_MS);
        } else {
          const message = isObject(body) && typeof body.error === "string"
            ? body.error : "The requirements could not be prepared.";
          setState({ kind: "failed", id: runningId!, message });
        }
      } catch (error) {
        if (controller.signal.aborted) return;
        setState({ kind: "failed", id: runningId!,
          message: failure(error, "The requirements could not be prepared.") });
      }
    }
    void poll();
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [runningId]);

  const begin = useCallback(async (url: string) => {
    const forRequest = current.current;
    setState({ kind: "running", id: null });
    try {
      const response = await fetch(url, { method: "POST" });
      const id = responseRequestId(await readJson(response));
      if (current.current === forRequest) setState({ kind: "running", id });
    } catch (error) {
      if (current.current === forRequest) {
        setState({ kind: "failed", id: null,
          message: failure(error, "The requirements could not be prepared.") });
      }
    }
  }, []);

  /** Prepare the requirements from the chat branch's conversation. */
  const prepare = useCallback(() => {
    const chat = current.current;
    if (!chat) return;
    void begin(`/api/llm/requests/${encodeURIComponent(chat)}/requirements-preparations`);
  }, [begin]);

  /** Run the failed preparation again. */
  const retry = useCallback(() => {
    const failed = state.kind === "failed" ? state.id : null;
    if (failed) void begin(`/api/llm/requests/${encodeURIComponent(failed)}/retry`);
    else prepare();
  }, [begin, prepare, state]);

  const cancel = useCallback(() => setState({ kind: "idle" }), []);

  /** Start the session from the confirmed preview; opens it once it exists. */
  const start = useCallback(async (edited: Prepared) => {
    if (state.kind !== "preview" || state.starting) return;
    const { id, prepared: original } = state;
    setState({ kind: "preview", id, prepared: original, starting: true, error: "" });
    try {
      const response = await fetch(`/api/llm/requests/${encodeURIComponent(id)}/requirements-sessions`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          task: edited.task.trim(),
          kind: edited.kind,
          requirements: edited.requirements.map((item) => ({
            title: item.title.trim(),
            description: item.description.trim(),
            category: item.category,
            priority: item.priority,
          })),
        }),
      });
      const body = await readJson(response);
      const sessionId = isObject(body) && typeof body.session_id === "string" ? body.session_id : "";
      if (!sessionId) throw new Error("The backend did not return a session ID.");
      setState({ kind: "idle" });
      open(requirementsSessionLink(sessionId));
    } catch (error) {
      setState({ kind: "preview", id, prepared: original, starting: false,
        error: failure(error, "The requirements session could not be started.") });
    }
  }, [state]);

  return { state, prepare, retry, cancel, start };
}

function validRequirements(task: string, items: PreparedRequirement[]) {
  const text = task.trim();
  return (
    text.length >= 1 && text.length <= MAX_TASK &&
    items.length <= MAX_REQUIREMENTS &&
    items.every((item) => {
      const title = item.title.trim();
      const description = item.description.trim();
      return title.length >= 1 && title.length <= MAX_TITLE &&
        description.length >= 1 && description.length <= MAX_DESCRIPTION;
    })
  );
}

/** The preview of what was prepared: the task, the proposed kind and the requirements, all
 * editable. The session starts only when the user confirms it. */
export function RequirementsPreview({ initial, starting, error, onStart, onCancel }: {
  initial: Prepared;
  starting: boolean;
  error: string;
  onStart: (edited: Prepared) => void;
  onCancel: () => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [task, setTask] = useState(initial.task);
  const [kind, setKind] = useState<PreparedKind>(initial.kind);
  const [items, setItems] = useState<PreparedRequirement[]>(initial.requirements);

  useEffect(() => {
    const element = dialog.current;
    if (!element || element.open) return;
    if (typeof element.showModal === "function") element.showModal();
    else element.setAttribute("open", "");
  }, []);

  function change(index: number, patch: Partial<PreparedRequirement>) {
    setItems((current) => current.map((item, position) => (position === index ? { ...item, ...patch } : item)));
  }

  const valid = validRequirements(task, items);

  return (
    <dialog ref={dialog} className="prepared-dialog" aria-labelledby="prepared-title"
      onCancel={(event) => {
        event.preventDefault();
        if (!starting) onCancel();
      }}>
      <form onSubmit={(event) => {
        event.preventDefault();
        if (valid && !starting) onStart({ task, kind, requirements: items });
      }}>
        <h2 id="prepared-title">Start a requirements interview</h2>
        <p className="prepared-intro">
          This is what was prepared from the conversation. Edit anything, then confirm to start
          the interview in the chat's repository and branch.
        </p>

        <label className="prepared-field" htmlFor="prepared-task">Task description</label>
        <textarea id="prepared-task" rows={6} value={task} maxLength={MAX_TASK} disabled={starting}
          onChange={(event) => setTask(event.target.value)} />

        <label className="prepared-field" htmlFor="prepared-kind">Kind of task</label>
        <select id="prepared-kind" value={kind} disabled={starting}
          onChange={(event) => setKind(event.target.value as PreparedKind)}>
          {kinds.map(([value, label]) => <option key={value} value={value}>{label}</option>)}
        </select>

        <h3>Requirements ({items.length})</h3>
        {items.length === 0 && <p className="prepared-intro">No requirements were prepared.</p>}
        <ol className="prepared-requirements">
          {items.map((item, index) => (
            <li key={index}>
              <div className="prepared-requirement-head">
                <label className="visually-hidden" htmlFor={`prepared-title-${index}`}>Title of requirement {index + 1}</label>
                <input id={`prepared-title-${index}`} value={item.title} maxLength={MAX_TITLE}
                  placeholder="Title" disabled={starting}
                  onChange={(event) => change(index, { title: event.target.value })} />
                <label className="visually-hidden" htmlFor={`prepared-category-${index}`}>Category of requirement {index + 1}</label>
                <select id={`prepared-category-${index}`} value={item.category} disabled={starting}
                  onChange={(event) => change(index, { category: event.target.value as PreparedCategory })}>
                  {categories.map(([value, label]) => <option key={value} value={value}>{label}</option>)}
                </select>
                <label className="visually-hidden" htmlFor={`prepared-priority-${index}`}>Priority of requirement {index + 1}</label>
                <select id={`prepared-priority-${index}`} value={item.priority} disabled={starting}
                  onChange={(event) => change(index, { priority: event.target.value as PreparedPriority })}>
                  {priorities.map((value) => <option key={value} value={value}>{value}</option>)}
                </select>
                <button type="button" disabled={starting} aria-label={`Remove requirement ${index + 1}`}
                  onClick={() => setItems((current) => current.filter((_, position) => position !== index))}>
                  Remove
                </button>
              </div>
              <label className="visually-hidden" htmlFor={`prepared-description-${index}`}>Description of requirement {index + 1}</label>
              <textarea id={`prepared-description-${index}`} rows={2} value={item.description}
                maxLength={MAX_DESCRIPTION} placeholder="Description" disabled={starting}
                onChange={(event) => change(index, { description: event.target.value })} />
            </li>
          ))}
        </ol>
        <button type="button" disabled={starting || items.length >= MAX_REQUIREMENTS}
          onClick={() => setItems((current) => [...current,
            { title: "", description: "", category: "functional", priority: "should" }])}>
          Add a requirement
        </button>

        {!valid && (
          <p className="prepared-problem" role="status">
            The task and every requirement's title and description must be filled in.
          </p>
        )}
        {error && <p className="prepared-problem" role="alert">{error}</p>}

        <div className="force-dialog-actions">
          <button type="button" onClick={onCancel} disabled={starting}>Cancel</button>
          <button type="submit" className="run-button" disabled={!valid || starting}>
            {starting ? "Starting…" : "Start interview"}
          </button>
        </div>
      </form>
    </dialog>
  );
}
