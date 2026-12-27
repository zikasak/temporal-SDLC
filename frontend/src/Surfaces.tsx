import { createContext, useContext, useEffect, useState } from "react";
import { errorMessage, failure, isObject, readBody } from "./api";

// One runner digest of a repository's surface and the administrator's latest decision on it
// (the API's SurfaceApproval). A surface is what a project's tests observe; its runner code
// is approved by the administrator before a delivery runs it.
export type SurfaceStatus = "pending" | "approved" | "rejected";
export type SurfaceApproval = {
  repository: string;
  surface: string;
  kind: string;
  description: string | null;
  digest: string;
  status: SurfaceStatus;
  // Whether this is still the surface's current digest, so the decision can be changed.
  current: boolean;
  source: "base_branch" | "delivery_branch";
  branch: string;
  delivery_workflow_id: string | null;
  diff: string | null;
  decided_by: string | null;
  decided_at: string | null;
  rejection_notice: "pull_request_comment" | "issue" | "permission_missing" | null;
  rejection_notice_url: string | null;
  seen_at: string;
};

const statuses: SurfaceStatus[] = ["pending", "approved", "rejected"];
const notices = ["pull_request_comment", "issue", "permission_missing"];

function optionalText(value: unknown) {
  return typeof value === "string" && value !== "" ? value : null;
}

function surfaceApproval(value: unknown): SurfaceApproval | null {
  if (!isObject(value) || typeof value.repository !== "string" || typeof value.surface !== "string" ||
      typeof value.digest !== "string" || !statuses.includes(value.status as SurfaceStatus)) return null;
  return {
    repository: value.repository,
    surface: value.surface,
    kind: typeof value.kind === "string" ? value.kind : "",
    description: optionalText(value.description),
    digest: value.digest,
    status: value.status as SurfaceStatus,
    current: value.current === true,
    source: value.source === "delivery_branch" ? "delivery_branch" : "base_branch",
    branch: typeof value.branch === "string" ? value.branch : "",
    delivery_workflow_id: optionalText(value.delivery_workflow_id),
    diff: optionalText(value.diff),
    decided_by: optionalText(value.decided_by),
    decided_at: optionalText(value.decided_at),
    rejection_notice: notices.includes(value.rejection_notice as string)
      ? value.rejection_notice as SurfaceApproval["rejection_notice"] : null,
    rejection_notice_url: optionalText(value.rejection_notice_url),
    seen_at: typeof value.seen_at === "string" ? value.seen_at : "",
  };
}

/** The approvals of a response's list; an entry that is not one is left out. */
export function surfaceApprovals(value: unknown): SurfaceApproval[] {
  return Array.isArray(value)
    ? value.map(surfaceApproval).filter((item): item is SurfaceApproval => item !== null)
    : [];
}

function sameDigest(a: SurfaceApproval, b: SurfaceApproval) {
  return a.repository.toLowerCase() === b.repository.toLowerCase() && a.surface === b.surface && a.digest === b.digest;
}

/** The row with the decision the server recorded on its digest: only the status, who
 * decided and the rejection notice change; the row keeps its own source, branch, delivery
 * and whether it is current. A row that is no longer current is not changed. */
function withDecision(item: SurfaceApproval, updated: SurfaceApproval): SurfaceApproval {
  if (!sameDigest(item, updated) || !item.current) return item;
  return {
    ...item,
    status: updated.status,
    decided_by: updated.decided_by,
    decided_at: updated.decided_at,
    rejection_notice: updated.rejection_notice,
    rejection_notice_url: updated.rejection_notice_url,
  };
}

/** Whether the signed-in user is the administrator: the app provides it from the user it
 * holds (GET /auth/me at sign-in), so it follows the user across sign-out and sign-in. */
export const AdministratorContext = createContext(false);
export function useIsAdmin() {
  return useContext(AdministratorContext);
}

/** The signed-in user's effective permissions, provided the same way. */
export const PermissionsContext = createContext<string[]>([]);
export function useHasPermission(permission: string) {
  return useContext(PermissionsContext).includes(permission);
}

const STATUS_LABELS: Record<SurfaceStatus, string> = {
  pending: "Waiting for approval", approved: "Approved", rejected: "Rejected",
};

const NOTICE_LABELS: Record<string, string> = {
  pull_request_comment: "The repository was told by a comment on the pull request.",
  issue: "The repository was told by an issue.",
  permission_missing: "The repository could not be told: the GitHub App lacks the permission.",
};

function decisionPath(item: SurfaceApproval) {
  const [owner, repo] = item.repository.split("/");
  return `/api/surfaces/${encodeURIComponent(owner)}/${encodeURIComponent(repo ?? "")}/` +
    `${encodeURIComponent(item.surface)}/digests/${encodeURIComponent(item.digest)}/decision`;
}

/** One digest: its surface, status, decision and runner-file diff; a user with
 * surfaces.decide can approve or reject it while it is the surface's current one.
 * Anyone else sees it read-only. */
function Approval({ item, canDecide, onDecided }: {
  item: SurfaceApproval; canDecide: boolean; onDecided: (item: SurfaceApproval) => void;
}) {
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");

  async function decide(decision: "approve" | "reject") {
    setBusy(decision);
    setError("");
    try {
      const response = await fetch(decisionPath(item), {
        method: "PUT", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ decision }),
      });
      const body = await readBody(response);
      if (!response.ok) throw new Error(errorMessage(body, response.status));
      const updated = surfaceApproval(body);
      if (!updated) throw new Error("The backend returned an invalid decision.");
      onDecided(updated);
    } catch (caught) {
      setError(failure(caught, "Could not record the decision."));
    } finally {
      setBusy("");
    }
  }

  const decideNow = canDecide && item.current;
  return (
    <li className={`surface-approval surface-${item.status}`}>
      <div className="surface-summary">
        <strong>{item.surface}</strong>{" "}
        <span className="surface-kind">{item.kind}</span>{" "}
        <span className={`surface-status surface-status-${item.status}`}>{STATUS_LABELS[item.status]}</span>
        {!item.current && <span className="field-hint"> · replaced by newer runner files</span>}
        {item.description && <p>{item.description}</p>}
        <p className="surface-meta">
          {item.source === "delivery_branch" ? "Delivery branch" : "Base branch"} {item.branch} · digest{" "}
          <code title={item.digest}>{item.digest.slice(0, 12)}</code>
          {item.decided_by && ` · ${item.status === "approved" ? "approved" : "rejected"} by ${item.decided_by}`}
        </p>
        {item.rejection_notice && <p className="surface-meta">
          {NOTICE_LABELS[item.rejection_notice]}
          {item.rejection_notice_url && <> <a href={item.rejection_notice_url} target="_blank" rel="noreferrer">Open</a></>}
        </p>}
      </div>
      {item.diff && <details className="surface-diff">
        <summary>Diff of the runner files</summary>
        <pre>{item.diff}</pre>
      </details>}
      {decideNow && <div className="repository-actions surface-actions">
        {item.status !== "approved" && <button type="button" className="submit-button" disabled={!!busy}
          onClick={() => void decide("approve")}>{busy === "approve" ? "Approving…" : "Approve"}</button>}
        {item.status !== "rejected" && <button type="button" className="workflows-refresh" disabled={!!busy}
          onClick={() => void decide("reject")}>{busy === "reject" ? "Rejecting…" : "Reject"}</button>}
      </div>}
      {error && <p className="connector-error" role="alert">{error}</p>}
    </li>
  );
}

/** The runner code a delivery changed, in its flow panel: while it waits, the diff of the
 * runner files and, for a user with surfaces.decide, Approve and Reject. */
export function RunnerApprovals({ approvals }: { approvals: SurfaceApproval[] }) {
  const isAdmin = useIsAdmin();
  const hasDecisionPermission = useHasPermission("surfaces.decide");
  const canDecide = isAdmin || hasDecisionPermission;
  const [decided, setDecided] = useState<SurfaceApproval[]>([]);
  if (!approvals.length) return null;
  const shown = approvals.map((item) => decided.reduce(withDecision, item));
  const waiting = shown.some((item) => item.status === "pending");
  const rejected = shown.some((item) => item.status === "rejected");
  return (
    <section className="runner-approvals" aria-labelledby="runner-approvals-title">
      <h3 id="runner-approvals-title">Runner code</h3>
      {waiting && <p role="status">
        This delivery changed the runner code of {shown.length === 1 ? "a surface" : "surfaces"} and waits for
        a decision before it runs {shown.length === 1 ? "it" : "them"}.
        {!canDecide && " Only a user with the surfaces.decide permission can approve or reject it."}
      </p>}
      {rejected && <p role="alert">The runner code was rejected, which ended the delivery.</p>}
      <ul className="surface-list">
        {shown.map((item) => <Approval key={`${item.surface}:${item.digest}`} item={item} canDecide={canDecide}
          onDecided={(updated) => setDecided((current) => [...current.filter((other) => !sameDigest(other, updated)), updated])} />)}
      </ul>
    </section>
  );
}

/** The Settings page's Surfaces section: every repository's surfaces and their runner
 * digests, pending, approved and rejected; decided with surfaces.decide. */
export default function SurfaceSettings() {
  const isAdmin = useIsAdmin();
  const hasDecisionPermission = useHasPermission("surfaces.decide");
  const canDecide = isAdmin || hasDecisionPermission;
  const [items, setItems] = useState<SurfaceApproval[] | null>(null);
  const [error, setError] = useState("");

  useEffect(() => {
    const controller = new AbortController();
    void (async () => {
      try {
        const response = await fetch("/api/surfaces", { signal: controller.signal });
        const body = await readBody(response);
        if (!response.ok) throw new Error(errorMessage(body, response.status));
        if (!Array.isArray(body)) throw new Error("The backend returned an invalid surface list.");
        if (!controller.signal.aborted) { setItems(surfaceApprovals(body)); setError(""); }
      } catch (caught) {
        if (!controller.signal.aborted) setError(failure(caught, "Could not load the surfaces."));
      }
    })();
    return () => controller.abort();
  }, []);

  function decided(updated: SurfaceApproval) {
    setItems((current) => (current ?? []).map((item) => withDecision(item, updated)));
  }

  const repositories = [...new Set((items ?? []).map((item) => item.repository))];
  return (
    <section className="workflow-settings surfaces-settings" aria-labelledby="surfaces-title">
      <div className="settings-heading">
        <h2 id="surfaces-title">Surfaces</h2>
        <p>
          A repository declares what its tests can observe in <code>.sdlc/surfaces.yaml</code>. Each surface's
          runner code is approved before a delivery runs it; any change to its files
          asks again.{!canDecide && " You can see the surfaces and their status; only a user with the surfaces.decide permission can decide."}
        </p>
      </div>
      {error && <p className="connector-error" role="alert">{error}</p>}
      {!items && !error && <p role="status">Loading the surfaces…</p>}
      {items && !items.length && <p className="settings-hint">No repository has surfaces yet.</p>}
      {repositories.map((repository) => (
        <div key={repository} className="surface-repository">
          <h3>{repository}</h3>
          <ul className="surface-list">
            {(items ?? []).filter((item) => item.repository === repository).map((item) => (
              <Approval key={`${item.surface}:${item.digest}:${item.source}:${item.delivery_workflow_id ?? ""}`}
                item={item} canDecide={canDecide} onDecided={decided} />
            ))}
          </ul>
        </div>
      ))}
    </section>
  );
}
