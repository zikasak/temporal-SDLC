import { useEffect, useState } from "react";
import { errorMessage, failure, isObject, readBody } from "./api";

/** What a completed deletion reports: whether the delivery's pull request was closed. */
export type TaskFlowDeletion = {
  task_flow_id: string;
  pull_request_status: "none" | "closed" | "left_open";
  pull_request_url: string | null;
};

/** The window event a deleted task flow is announced with: the Flows page lists again and
 * shows what became of the pull request, and an open session panel closes. */
export const TASK_FLOW_DELETED = "task-flow-deleted";

function deletion(value: unknown): TaskFlowDeletion {
  if (!isObject(value) || typeof value.task_flow_id !== "string") {
    throw new Error("The backend returned an invalid answer to the deletion.");
  }
  const status = value.pull_request_status;
  return {
    task_flow_id: value.task_flow_id,
    pull_request_status: status === "closed" || status === "left_open" ? status : "none",
    pull_request_url: typeof value.pull_request_url === "string" ? value.pull_request_url : null,
  };
}

/** Deletes a task flow for good through the API; throws with the backend's message when a
 * step failed, which a repeated call finishes. */
export async function deleteTaskFlow(taskFlowId: string): Promise<TaskFlowDeletion> {
  const response = await fetch(`/api/workflows/${encodeURIComponent(taskFlowId)}`, {
    method: "DELETE",
  });
  const body = await readBody(response);
  if (!response.ok) throw new Error(errorMessage(body, response.status));
  return deletion(body);
}

type Step = "closed" | "confirm" | "confirm-running" | "deleting";

/** A "Delete" button with its confirmations: one that says the deletion cannot be undone
 * and, for a flow that is still running (or not known to have closed), one that says it is
 * stopped. A failed deletion shows what failed and can be tried again. */
export function DeleteTaskFlow({ taskFlowId, name, running, onDeleted }: {
  taskFlowId: string;
  name: string | null;
  /** Whether the flow is running; null when that is not known, which asks as if it were. */
  running: boolean | null;
  onDeleted?: (result: TaskFlowDeletion) => void;
}) {
  const [step, setStep] = useState<Step>("closed");
  const [error, setError] = useState("");
  const label = name ? `“${name}”` : "this task flow";

  useEffect(() => {
    setStep("closed");
    setError("");
  }, [taskFlowId]);

  async function remove() {
    setStep("deleting");
    setError("");
    try {
      const result = await deleteTaskFlow(taskFlowId);
      setStep("closed");
      onDeleted?.(result);
      window.dispatchEvent(new CustomEvent<TaskFlowDeletion>(TASK_FLOW_DELETED, { detail: result }));
    } catch (caught) {
      // Back to the first confirmation, with the failure shown and the deletion to repeat.
      setError(failure(caught, "Could not delete the task flow."));
      setStep("confirm");
    }
  }

  function confirmed() {
    if (running === false) void remove();
    else setStep("confirm-running");
  }

  if (step === "closed") {
    return (
      <span className="delete-flow">
        <button type="button" className="delete-flow-button" onClick={() => setStep("confirm")}>
          Delete
        </button>
      </span>
    );
  }

  return (
    <div className="delete-flow delete-flow-confirm" role="alertdialog"
      aria-label="Delete the task flow" aria-busy={step === "deleting"}>
      {step === "confirm-running" ? (
        <p>
          {label} is still running. Deleting it stops it at once, without finishing what it
          is doing.
        </p>
      ) : (
        <p>
          Delete {label}? This permanently removes the task flow, its sessions and documents
          and closes its open pull request. It cannot be undone.
        </p>
      )}
      {error && <p className="connector-error" role="alert">{error}</p>}
      <div className="delete-flow-actions">
        <button type="button" className="delete-flow-button" disabled={step === "deleting"}
          onClick={() => step === "confirm" && !error ? confirmed() : void remove()}>
          {step === "deleting" ? "Deleting…"
            : error ? "Try again"
            : step === "confirm-running" ? "Stop and delete" : "Delete permanently"}
        </button>
        <button type="button" disabled={step === "deleting"}
          onClick={() => {
            setStep("closed");
            setError("");
          }}>
          Cancel
        </button>
      </div>
    </div>
  );
}

type Entry = { status: string; name: string | null; deletable: boolean | null };

const MAX_PAGES = 5;

/** The task flow's entry in the list of task flows, newest first; null when it is not among
 * the first pages, undefined while it is being looked up. */
function useTaskFlowEntry(taskFlowId: string): Entry | null | undefined {
  const [entry, setEntry] = useState<Entry | null | undefined>(undefined);

  useEffect(() => {
    const controller = new AbortController();
    setEntry(undefined);
    (async () => {
      let token: string | null = null;
      for (let page = 0; page < MAX_PAGES; page++) {
        const params = new URLSearchParams({ type: "TaskWorkflow", top_level: "true" });
        if (token) params.set("page_token", token);
        const response = await fetch(`/api/workflows?${params}`, { signal: controller.signal });
        const body = await readBody(response);
        if (!response.ok || !isObject(body) || !Array.isArray(body.workflows)) return null;
        const found = body.workflows.find(
          (item) => isObject(item) && item.workflow_id === taskFlowId);
        if (isObject(found)) {
          return {
            status: typeof found.status === "string" ? found.status : "",
            name: typeof found.name === "string" ? found.name : null,
            deletable: typeof found.deletable === "boolean" ? found.deletable : null,
          };
        }
        token = typeof body.next_page_token === "string" ? body.next_page_token : null;
        if (!token) break;
      }
      return null;
    })()
      .then((result) => {
        if (!controller.signal.aborted) setEntry(result);
      })
      .catch(() => {
        if (!controller.signal.aborted) setEntry(null);
      });
    return () => controller.abort();
  }, [taskFlowId]);

  return entry;
}

/** The delete button of a session's task flow, for the user who may delete it. After the
 * deletion the session is gone, so the open panel closes. */
export function SessionDeleteTaskFlow({ taskFlowId }: { taskFlowId: string }) {
  const entry = useTaskFlowEntry(taskFlowId);
  // Shown only when the backend said the signed-in user may delete the flow.
  if (!entry || entry.deletable !== true) return null;
  return (
    <div className="request-id">
      <DeleteTaskFlow taskFlowId={taskFlowId} name={entry.name}
        running={entry.status === "running" || entry.status === "continued_as_new"} />
    </div>
  );
}
