import { useEffect, useRef, useState, type FormEvent } from "react";
import { failure, isObject, readJson } from "./api";
import { ApiModelSection, isApiModel, type ApiModel } from "./ApiModel";
import { ArchitectureSection, architectureStructure, type ArchitectureStructure } from "./Architecture";
import {
  DeliveryResults, OpenQuestionsForm, answeredProgress, decidedProgress, deliveryPending, deliveryProgress, retriedProgress,
  type DeliveryProgress, type GenerationStage, type OpenAnswers,
} from "./Delivery";
import { Composer, ComposerActions, ComposerSection } from "./Composer";
import ForkButton from "./ForkButton";
import { AskedQuestions, type Question } from "./Questions";
import RepositoryPicker, { RepositorySummary } from "./RepositoryPicker";
import { SessionDetails } from "./SessionDetails";
import {
  repositoryCheckout, repositorySelection, selectionInput, type RepositoryCheckout, type RepositorySelection,
} from "./github";
import {
  ConversationMarkdown, RequirementLookupProvider, type LookupRequirement,
} from "./RequirementLookup";
import {
  baseSessionRecord, forkedFrom, lookupRequirements, sessionMessages, taskFlowId,
} from "./session-record";
import {
  ForceDialog, ReviewPanel, messageWarning, requirementsReview, type RequirementsReview,
} from "./RequirementsReview";
import { flowStepsLink, rememberSessionId, urlParam } from "./url";
import { SessionDeleteTaskFlow } from "./DeleteTaskFlow";
import { SpoilerSection } from "./Spoiler";
import { UserMessage } from "./MentionChip";

type OnboardingStatus =
  | "preparing"
  | "awaiting_confirmation"
  | "declined"
  | "drafting"
  | "interviewing"
  | "turn_running"
  | "finalizing"
  | "completed"
  | "failed"
  | "superseded";
type Artifact = "contract" | "contract_tests" | "dockerfile";
// The user's choice about what the branch already has.
type Decision = "replace" | "decline" | "architecture_only";
type Category = "functional" | "non_functional" | "technical";

type Requirement = {
  id: string;
  category: Category;
  title: string;
  description: string;
  priority: "must" | "should" | "could";
  rationale?: string;
  /** The architecture component it is grouped under; null or absent while it has none. */
  component?: string | null;
};

// A surface the onboarding detected and drafted, with its smoke test (the API's OnboardingSurface).
type SurfaceDraft = {
  name: string;
  kind: string;
  description: string;
  smoke_test: "not_started" | "running" | "passed" | "failed";
  excluded: boolean;
  error: string | null;
};

const smokeTests = ["not_started", "running", "passed", "failed"];
const smokeLabels: Record<SurfaceDraft["smoke_test"], string> = {
  not_started: "smoke test not run yet", running: "smoke test running", passed: "smoke test passed",
  failed: "smoke test failed",
};

function surfaceDrafts(value: unknown): SurfaceDraft[] {
  if (!Array.isArray(value)) return [];
  return value.flatMap((item): SurfaceDraft[] => {
    if (!isObject(item) || typeof item.name !== "string" || typeof item.kind !== "string") return [];
    return [{
      name: item.name,
      kind: item.kind,
      description: typeof item.description === "string" ? item.description : "",
      smoke_test: smokeTests.includes(item.smoke_test as string)
        ? item.smoke_test as SurfaceDraft["smoke_test"] : "not_started",
      excluded: item.excluded === true,
      error: typeof item.error === "string" ? item.error : null,
    }];
  });
}

type Session = {
  session_id: string;
  status: OnboardingStatus;
  repository: RepositorySelection | null;
  // The top-level task flow the onboarding interview is a stage of, with its requirements
  // review and delivery; null for onboardings from before.
  task_flow_id: string | null;
  // The requirements review of the drafted requirements, run when finalizing.
  review: RequirementsReview;
  checkout: RepositoryCheckout | null;
  forked_from: { session_id: string; message_index: number } | null;
  existing_contract: boolean;
  existing_artifacts: Artifact[];
  replaced_contract: boolean;
  // Whether the branch's contract lacks its architecture, which offers adding only it, and
  // whether the user chose to.
  architecture_missing: boolean;
  architecture_only: boolean;
  architecture_structure: ArchitectureStructure | null;
  // An assistant message's questions are answered by the next user message.
  messages: { role: "user" | "assistant"; content: string; questions: Question[] }[];
  requirements: Requirement[];
  // Every requirement a mentioned requirement ID can refer to, shown on hover or tap.
  lookup_requirements: LookupRequirement[];
  api: ApiModel;
  language: string | null;
  // The surfaces detected in the repository with their smoke tests, and whether the
  // project serves HTTP (null until detected).
  surfaces: SurfaceDraft[];
  http_surface: boolean | null;
  problems: string[];
  error: string | null;
  // The delivery of the contract, contract tests and Dockerfile, once finalized.
  delivery: DeliveryProgress | null;
};

const statuses: OnboardingStatus[] = [
  "preparing", "awaiting_confirmation", "declined", "drafting", "interviewing", "turn_running",
  "finalizing", "completed", "failed", "superseded",
];
const pendingStatuses: OnboardingStatus[] = ["preparing", "drafting", "turn_running", "finalizing"];
// An onboarding in one of these is over: it takes no messages and cannot be forked.
const finishedStatuses: OnboardingStatus[] = ["completed", "failed", "declined", "superseded"];
const statusLabels: Record<OnboardingStatus, string> = {
  preparing: "Checking out repository",
  awaiting_confirmation: "Waiting for your decision",
  declined: "Declined",
  drafting: "Drafting the contract",
  interviewing: "Reviewing drafts",
  turn_running: "Thinking",
  finalizing: "Finalizing",
  completed: "Delivering",
  failed: "Failed",
  superseded: "Superseded by a fork",
};
const artifactLabels: Record<Artifact, string> = {
  contract: "a contract in contracts/",
  contract_tests: "contract tests in contract-tests/",
  dockerfile: "a root Dockerfile",
};
const categories: [Category, string][] = [
  ["functional", "Functional"],
  ["non_functional", "Non-functional"],
  ["technical", "Technical"],
];
const NOT_DRAFTED = "The contract has not been drafted yet.";

/** The link that opens an onboarding's view over the Flows page. */
export function onboardingLink(sessionId: string) {
  return `?mode=onboarding&session_id=${encodeURIComponent(sessionId)}`;
}

function sessionIdResult(body: unknown): string {
  if (typeof body !== "object" || body === null || !("session_id" in body) ||
      typeof body.session_id !== "string") {
    throw new Error("The backend did not return a session ID.");
  }
  return body.session_id;
}

/** Starts onboarding the repository's branch; returns the onboarding's session ID. */
export async function startOnboarding(repository: RepositorySelection): Promise<string> {
  const response = await fetch("/api/onboarding/sessions", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ repository: selectionInput(repository) }),
  });
  const body = await readJson(response);
  return sessionIdResult(body);
}

function isRequirement(item: unknown): item is Requirement {
  return isObject(item) && typeof item.id === "string" &&
    categories.some(([category]) => category === item.category) &&
    typeof item.title === "string" && typeof item.description === "string" &&
    typeof item.priority === "string";
}

function sessionRecord(value: unknown): Session {
  const base = baseSessionRecord(value, statuses, "The backend returned an invalid onboarding.");
  if (
    !Array.isArray(base.requirements) ||
    !base.requirements.every(isRequirement) ||
    !isApiModel(base.api) ||
    !Array.isArray(base.problems) ||
    !Array.isArray(base.existing_artifacts)
  ) {
    throw new Error("The backend returned an invalid onboarding.");
  }
  const repository = repositorySelection(base.repository);
  return {
    session_id: base.session_id,
    status: base.status as OnboardingStatus,
    repository,
    task_flow_id: taskFlowId(base),
    review: requirementsReview(base.review),
    checkout: repositoryCheckout(base.checkout),
    forked_from: forkedFrom(base),
    existing_contract: base.existing_contract === true,
    existing_artifacts: base.existing_artifacts.filter(
      (item): item is Artifact => typeof item === "string" && item in artifactLabels),
    replaced_contract: base.replaced_contract === true,
    architecture_missing: base.architecture_missing === true,
    architecture_only: base.architecture_only === true,
    architecture_structure: architectureStructure(base.architecture_structure),
    messages: sessionMessages(base),
    requirements: base.requirements as Requirement[],
    lookup_requirements: lookupRequirements(base),
    api: base.api,
    language: typeof base.language === "string" ? base.language : null,
    surfaces: surfaceDrafts(base.surfaces),
    http_surface: typeof base.http_surface === "boolean" ? base.http_surface : null,
    problems: base.problems.filter((item): item is string => typeof item === "string"),
    error: typeof base.error === "string" ? base.error : null,
    delivery: isObject(base.delivery) ? deliveryProgress(base.delivery, repository) : null,
  };
}

function artifactList(artifacts: Artifact[]) {
  const labels = artifacts.map((item) => artifactLabels[item]);
  return labels.length < 2 ? labels.join("") : `${labels.slice(0, -1).join(", ")} and ${labels.at(-1)}`;
}

export default function Onboarding() {
  const [sessionId, setSessionId] = useState(() => urlParam("session_id"));
  const [lookupId, setLookupId] = useState(() => urlParam("session_id"));
  const [refreshKey, setRefreshKey] = useState(0);
  const [session, setSession] = useState<Session | null>(null);
  const [message, setMessage] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [retryingGeneration, setRetryingGeneration] = useState<GenerationStage | null>(null);
  const [error, setError] = useState("");
  const [repositoryChoice, setRepositoryChoice] = useState<RepositorySelection | null>(null);
  // Whether the warning before finalizing despite the requirements review is shown.
  const [confirmingForce, setConfirmingForce] = useState(false);
  const conversation = useRef<HTMLDivElement>(null);
  const chatEnd = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!sessionId) return;
    const controller = new AbortController();
    let timer: number | undefined;

    async function poll() {
      try {
        const response = await fetch(
          `/api/onboarding/sessions/${encodeURIComponent(sessionId)}`,
          { signal: controller.signal },
        );
        const body = await readJson(response);
        if (controller.signal.aborted) return;
        const record = sessionRecord(body);
        setSession(record);
        setError("");
        if (pendingStatuses.includes(record.status) ||
            (record.status === "completed" && (!record.delivery || deliveryPending(record.delivery)))) {
          timer = window.setTimeout(poll, 2000);
        }
      } catch (caught) {
        if (controller.signal.aborted) return;
        setError(failure(caught, "Could not retrieve this onboarding."));
      }
    }

    void poll();
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [sessionId, refreshKey]);

  function openSession(id: string) {
    setSessionId(id);
    setLookupId(id);
    setRefreshKey((value) => value + 1);
    rememberSessionId("onboarding", id);
  }

  async function post(path: string, body?: unknown) {
    const response = await fetch(`/api/onboarding/sessions${path}`, {
      method: "POST",
      ...(body === undefined
        ? {}
        : { headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }),
    });
    const parsed = await readJson(response);
    return parsed;
  }

  /** Runs an action of the open onboarding, shows its effect at once and polls again. */
  async function act(action: (id: string) => Promise<unknown>, next: (current: Session) => Session,
                     fallback: string) {
    if (!session) return false;
    setSubmitting(true);
    setError("");
    try {
      await action(encodeURIComponent(session.session_id));
      setSession(next(session));
      setRefreshKey((value) => value + 1);
      return true;
    } catch (caught) {
      setError(failure(caught, fallback));
      return false;
    } finally {
      setSubmitting(false);
    }
  }

  async function start(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!repositoryChoice?.branch) return;
    setSubmitting(true);
    setError("");
    setSession(null);
    try {
      openSession(await startOnboarding(repositoryChoice));
    } catch (caught) {
      setError(failure(caught, "Could not start the onboarding."));
    } finally {
      setSubmitting(false);
    }
  }

  function sendMessage(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    void sendText();
  }

  async function sendText() {
    const content = message.trim();
    if (!content || !session) return;
    const warning = messageWarning(session.review);
    if (warning && !window.confirm(warning)) return;
    const sent = await act((id) => post(`/${id}/messages`, { message: content }), (current) => ({
      ...current, status: "turn_running", error: null,
      messages: [...current.messages, { role: "user", content, questions: [] }],
    }), "Could not send the message.");
    if (sent) setMessage("");
  }

  /** Sends each group of the open questions on its own: the interviewer's answers to
   * .../answers and each agent's to .../delivery/answers, one call per agent. */
  async function sendOpenAnswers({ interviewer, agents }: OpenAnswers) {
    if (!session) return [];
    setSubmitting(true);
    setError("");
    const id = encodeURIComponent(session.session_id);
    const sent: string[] = [];
    const errors: string[] = [];
    if (interviewer) {
      try {
        await post(`/${id}/answers`, { answers: interviewer });
        sent.push("interviewer");
      } catch (caught) {
        errors.push(failure(caught, "Could not send the answers to the interviewer."));
      }
    }
    for (const agent of agents) {
      try {
        await post(`/${id}/delivery/answers`, agent);
        sent.push(agent.workflow_id);
      } catch (caught) {
        errors.push(failure(caught, "Could not send the answers to the agent."));
      }
    }
    let next = session;
    if (interviewer && sent.includes("interviewer")) {
      const content = asked.map((item, index) => `${item.question}\n→ ${interviewer[index]}`).join("\n\n");
      next = {
        ...next, status: "turn_running", error: null,
        messages: [...next.messages, { role: "user", content, questions: [] }],
      };
    }
    for (const agent of agents) {
      if (sent.includes(agent.workflow_id) && next.delivery) {
        next = { ...next, delivery: answeredProgress(next.delivery, agent.workflow_id) };
      }
    }
    if (sent.length > 0) {
      setSession(next);
      setRefreshKey((value) => value + 1);
    }
    if (errors.length > 0) setError(errors.join(" "));
    setSubmitting(false);
    return sent;
  }

  function decideContract(decision: Decision) {
    const architectureOnly = decision === "architecture_only";
    return act((id) => post(`/${id}/contract-decision`, { decision }), (current) => ({
      ...current, error: null,
      replaced_contract: decision === "replace",
      architecture_only: architectureOnly,
      status: decision === "decline" ? "declined"
        : drafted(current) && current.architecture_only === architectureOnly ? "interviewing" : "drafting",
    }), "Could not record the decision.");
  }

  function retryTurn() {
    return act((id) => post(`/${id}/retry`), (current) => ({
      ...current, error: null, status: drafted(current) ? "turn_running" : "drafting",
    }), "Could not retry.");
  }

  function updateCheckout() {
    return act((id) => post(`/${id}/checkout`), (current) => ({
      ...current, error: null, status: "preparing",
    }), "Could not update the checkout.");
  }

  async function finalize(force = false) {
    // While the review's questions are open, the onboarding is only finalized despite them.
    if (!force && session?.review.questions_open) {
      setConfirmingForce(true);
      return false;
    }
    const done = await act((id) => post(`/${id}/finalize${force ? "?force=true" : ""}`), (current) => ({
      ...current, error: null, status: "finalizing",
    }), "Could not finalize the onboarding.");
    if (done) setConfirmingForce(false);
    return done;
  }

  function retryReview() {
    return act((id) => post(`/${id}/review/retry`), (current) => ({
      ...current, error: null, status: "finalizing",
      review: { ...current.review, status: "running", error: null },
    }), "Could not retry the review round.");
  }

  function decideFindings(instructions: string | null) {
    return act((id) => instructions === null
      ? post(`/${id}/delivery/findings/accept`)
      : post(`/${id}/delivery/findings/instructions`, { instructions }),
    (current) => ({ ...current, delivery: current.delivery && decidedProgress(current.delivery, instructions) }),
    instructions === null ? "Could not accept the findings." : "Could not send the instructions.");
  }

  async function retryGeneration(stage: GenerationStage) {
    if (!session?.delivery || deliveryPending(session.delivery)) return;
    setRetryingGeneration(stage);
    await act((id) => post(`/${id}/generation/retry`, { stage }), (current) => ({
      ...current,
      delivery: current.delivery && retriedProgress(current.delivery, stage, Boolean(current.checkout)),
    }), "Could not retry this step.");
    setRetryingGeneration(null);
  }

  async function forkSession(messageIndex: number) {
    if (!session) return;
    setSubmitting(true);
    setError("");
    try {
      const forkId = sessionIdResult(
        await post(`/${encodeURIComponent(session.session_id)}/fork`, { message_index: messageIndex }));
      setSession(null);
      setMessage("");
      openSession(forkId);
    } catch (caught) {
      setError(failure(caught, "Could not fork the onboarding."));
    } finally {
      setSubmitting(false);
    }
  }

  function retrieveSession(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const id = lookupId.trim();
    if (!id) return;
    setSession(null);
    setError("");
    openSession(id);
  }

  function startNew() {
    setSession(null);
    setRepositoryChoice(null);
    setSessionId("");
    setLookupId("");
    setMessage("");
    setError("");
    rememberSessionId("onboarding", "");
  }

  // Scroll to the latest turn, not past it to the drafts below.
  useEffect(() => {
    const el = conversation.current;
    const end = chatEnd.current;
    if (el && end) el.scrollTop = Math.max(0, end.offsetTop - el.clientHeight);
  }, [session?.messages.length, session?.status]);

  const last = session?.messages.at(-1);
  const unanswered = last?.role === "user" && session?.status === "interviewing";
  const isDrafted = session ? drafted(session) : false;
  const canCompose = session?.status === "interviewing" && isDrafted && !unanswered && !submitting;
  // Questions of the last message are answered with the form, not with a message; only the
  // review's questions can be dropped by writing a message instead.
  // Once the review of the drafts is over, its last questions are stale.
  const asked = session?.status === "interviewing" && last?.role === "assistant" ? last.questions : [];
  const interviewerAsks = Boolean(session) && session!.status !== "awaiting_confirmation" && asked.length > 0;
  const canMessage = canCompose && (asked.length === 0 || session.review.questions_open);
  const canRetry = session?.status === "interviewing" && (!isDrafted || unanswered) && !submitting;
  const canFinalize = canCompose && session.problems.length === 0;
  const reviewing = session?.review.status === "running";
  // Finalizing despite the review is possible while a round runs, too.
  const canForce = Boolean(session) && !submitting && !unanswered && isDrafted &&
    session!.problems.length === 0 &&
    (session!.status === "interviewing" || (session!.status === "finalizing" && reviewing));
  const canUpdateCheckout = Boolean(session?.checkout) && !submitting && !unanswered &&
    (session?.status === "interviewing" || session?.status === "awaiting_confirmation");
  const canFork = Boolean(session) && !submitting &&
    (session?.status === "interviewing" || session?.status === "awaiting_confirmation" || reviewing);
  const status = error ? "error" : session ? session.status : sessionId ? "loading" : "idle";

  const finalizeButton = session && !finishedStatuses.includes(session.status) && (
    <button className="generate-button" type="button" onClick={() => void finalize()}
      disabled={session.review.questions_open ? !canForce : !canFinalize}
      title={session.problems.length ? "Resolve the open problems first" : undefined}>
      {session.review.questions_open ? "Finalize anyway…"
        : session.review.status === "contradictions_found" || session.review.status === "failed"
          ? "Finalize (review again)" : "Finalize and deliver"}
    </button>
  );


  // A session that is over takes no more messages, so its answer area shows only the coding
  // agents' open questions, if any.
  const finished = session?.status === "completed" || session?.status === "failed" ||
    session?.status === "declined" || session?.status === "superseded";

  // The answer area: at the bottom under the conversation, or leading the page with the
  // start form while no session is open.
  const composer = (
    <ComposerSection labelledBy="onboarding-title" session={session?.session_id ?? ""}>
      <h2 id="onboarding-title" className={session ? "visually-hidden" : "composer-title"}>
        {session ? "Your review" : "New onboarding"}
      </h2>

      {interviewerAsks || (session?.delivery?.agent_questions.length ?? 0) > 0 ? (
        <OpenQuestionsForm questions={interviewerAsks ? asked : []}
          questionsKey={session?.messages.length ?? 0}
          questionsDisabled={!interviewerAsks || !canCompose}
          progress={session?.delivery} submitting={submitting} onSubmit={sendOpenAnswers}
          mentionSession={session?.session_id} />
      ) : null}

      {session?.status === "awaiting_confirmation" ? (
        <div className="message-form contract-decision" role="group" aria-label="Existing contract">
          <p className="connector-error" role="alert">
            The branch already has {artifactList(session.existing_artifacts)}. Onboarding replaces
            {session.existing_artifacts.length > 1 ? " them" : " it"}. Declining ends the
            onboarding and leaves the existing files unchanged.
            {session.architecture_missing && (
              <> Its contract has no contracts/architecture.md: you can also add only the
                architecture, drafted from the code, and leave every other file as it is.</>
            )}
          </p>
          <div className="onboarding-decisions">
            <button className="run-button" type="button" disabled={submitting}
              onClick={() => void decideContract("replace")}>
              <span>Replace and continue</span>
            </button>
            {session.architecture_missing && (
              <button className="run-button" type="button" disabled={submitting}
                onClick={() => void decideContract("architecture_only")}>
                <span>Add only the architecture</span>
              </button>
            )}
            <button className="generate-button" type="button" disabled={submitting}
              onClick={() => void decideContract("decline")}>
              Keep the existing files (decline)
            </button>
          </div>
        </div>
      ) : session ? (!finished && (
        <>
          {asked.length > 0 && session.review.questions_open && (
            <p className="field-hint">
              Or write a message instead of answering: it drops the questions, and the next
              review round starts when you finalize again.
            </p>
          )}
          <Composer id="onboarding-message" message={message} onChange={setMessage}
            mentionSession={session?.session_id}
            disabled={!canMessage} submitting={submitting} onSubmit={sendMessage}
            placeholder={asked.length > 0 && !session.review.questions_open
              ? "Answer the questions above first…"
              : asked.length > 0 ? "Change the drafts instead of answering…"
              : "Correct the drafts or answer…"} />
        </>
      )) : (
        !sessionId && (
          <form className="message-form" onSubmit={(event) => void start(event)}>
            <RepositoryPicker value={repositoryChoice} onChange={setRepositoryChoice}
              disabled={submitting} required />
            <button className="run-button" type="submit"
              disabled={submitting || !repositoryChoice?.branch}>
              <span>{submitting ? "Starting" : "Start onboarding"}</span>
              {submitting && <span className="spinner" aria-hidden="true" />}
            </button>
          </form>
        )
      )}
    </ComposerSection>
  );

  return (
    <RequirementLookupProvider requirements={session?.lookup_requirements ?? null}>
    <main className="page-shell">
      <div className={`workspace interview-workspace${session ? "" : " interview-start"}`}>
        {!session && composer}
        <section className="response-panel" aria-labelledby="onboarding-review-title">
          <div className="response-header">
            <div className="section-heading">
              <h2 id="onboarding-review-title">Review</h2>
            </div>
            <span className={`status status-${status}`}>
              <span className="status-dot" aria-hidden="true" />
              {status === "idle" && "Waiting"}
              {status === "loading" && "Loading"}
              {status === "error" && "Error"}
              {session && !error && (reviewing ? "Reviewing requirements" : statusLabels[session.status])}
            </span>
          </div>

          <ComposerActions open={!session}
            actions={session?.status === "awaiting_confirmation" ? null : finalizeButton}
            sessions={<>
              {session && (
                <button className="new-conversation" type="button" onClick={startNew}>
                  Start a new onboarding
                </button>
              )}
              <form className="lookup-form" onSubmit={retrieveSession}>
                <label htmlFor="onboarding-session-id">Retrieve by session ID</label>
                <div className="lookup-controls">
                  <input
                    id="onboarding-session-id"
                    value={lookupId}
                    onChange={(event) => setLookupId(event.target.value)}
                    placeholder="onboarding-session-..."
                    disabled={submitting}
                  />
                  <button type="submit" disabled={submitting || !lookupId.trim()}>Find</button>
                </div>
              </form>
              <p className="field-hint">
                <a href="?type=TaskWorkflow&origin=onboarding">All onboardings</a>
              </p>
            </>} />

          <SessionDetails show={Boolean(session || sessionId || submitting)}>
          <RepositorySummary repository={session?.repository ?? (submitting && !session ? repositoryChoice : null)}
            checkout={session?.checkout} onUpdate={canUpdateCheckout ? () => void updateCheckout() : undefined} />

          {sessionId && (
            <p className="request-id">
              Session ID <code>{sessionId}</code>
            </p>
          )}

          {session && session.existing_contract && session.status !== "awaiting_confirmation" && (
            <p className="request-id">
              The branch had {artifactList(session.existing_artifacts)}
              {session.replaced_contract ? "; the onboarding replaces it."
                : session.architecture_only ? "; the onboarding adds only its architecture." : "."}
            </p>
          )}

          {session && session.surfaces.length > 0 && (
            <section className="surface-drafts" aria-labelledby="surface-drafts-title">
              <h3 id="surface-drafts-title">Surfaces</h3>
              <p className="field-hint">
                {session.http_surface === false
                  ? "No HTTP surface: no API, HTTP contract tests or root Dockerfile are produced, and the drafted surfaces are what is verified."
                  : "Each surface's runner is built and smoke-tested before publishing; one that fails is left out."}
              </p>
              <ul className="surface-list">
                {session.surfaces.map((item) => (
                  <li key={item.name} className={`surface-approval${item.excluded ? " surface-rejected" : ""}`}>
                    <strong>{item.name}</strong> <span className="surface-kind">{item.kind}</span>{" "}
                    <span className="field-hint">
                      {item.excluded ? "excluded: " : ""}{item.kind === "http" && item.smoke_test === "not_started"
                        ? "verified by the delivery's contract tests" : smokeLabels[item.smoke_test]}
                    </span>
                    {item.description && <p>{item.description}</p>}
                    {item.error && <p className="connector-error" role="alert">{item.error}</p>}
                  </li>
                ))}
              </ul>
            </section>
          )}

          {session?.task_flow_id && (
            <p className="request-id">
              Part of a task flow:{" "}
              <a href={flowStepsLink(session.task_flow_id)}>show all its steps</a>
            </p>
          )}

          {session?.task_flow_id && <SessionDeleteTaskFlow taskFlowId={session.task_flow_id} />}

          {session?.forked_from && (
            <p className="fork-note">
              Forked after message {session.forked_from.message_index + 1} of another onboarding.
              <button type="button" onClick={() => {
                const origin = session.forked_from!.session_id;
                setSession(null);
                openSession(origin);
              }}>
                Open the original
              </button>
            </p>
          )}

          </SessionDetails>

          {session?.status === "superseded" && (
            <p className="fork-note">This onboarding was forked and ends here; continue in the fork.</p>
          )}
          {session?.status === "declined" && (
            <p className="fork-note">You kept the existing files. Nothing was changed.</p>
          )}

          <div
            ref={conversation}
            className="response-content"
            aria-live="polite"
            aria-busy={session ? pendingStatuses.includes(session.status) : Boolean(sessionId)}
          >
            {session && (
              <ol className="conversation-list">
                {session.messages.map((item, index) => (
                  <li className={`conversation-turn turn-${item.role}`} key={index}>
                    <span className="turn-label">{item.role === "user" ? "You" : "Analyst"}</span>
                    {item.role === "assistant" ? (
                      <div className="turn-content turn-markdown">
                        <ConversationMarkdown>{item.content}</ConversationMarkdown>
                        <AskedQuestions questions={item.questions} />
                      </div>
                    ) : (
                      <UserMessage text={item.content} session={session?.session_id} />
                    )}
                    <ForkButton role={item.role} disabled={!canFork}
                      onFork={() => void forkSession(index)} />
                  </li>
                ))}
              </ol>
            )}

            {session && !session.architecture_only && (
              <ReviewPanel review={session.review} disabled={submitting}
                onRetry={() => void retryReview()}
                onForce={canForce ? () => setConfirmingForce(true) : undefined} />
            )}

            {session && pendingStatuses.includes(session.status) && (
              <div className="pending-answer" role="status">
                <span className="loading-line" aria-hidden="true" />
                <p>
                  {session.status === "finalizing" && reviewing
                    ? "Reviewing the drafted requirements for contradictions…"
                    : session.status === "preparing"
                    ? "Checking out the repository…"
                    : session.status === "drafting"
                      ? session.architecture_only
                        ? "Reading the code and drafting the architecture…"
                        : "Reading the code and drafting the requirements, the architecture, the API and the language…"
                      : session.status === "finalizing"
                        ? "Fixing the drafts as the contract…"
                        : "Waiting for the analyst…"}
                </p>
              </div>
            )}

            <div ref={chatEnd} aria-hidden="true" />

            {session?.status === "completed" && (
              <section className="generated-documents" aria-label="Onboarding delivery">
                <h3>{session.architecture_only
                  ? "contracts/architecture.md and contracts/architecture.json"
                  : "Contract, contract tests and Dockerfile"}</h3>
                {session.delivery ? (
                  <DeliveryResults progress={session.delivery} onboarding retrying={retryingGeneration}
                    disabled={submitting || deliveryPending(session.delivery)}
                    onRetry={(stage) => void retryGeneration(stage)}
                    onFindings={decideFindings} />
                ) : <p role="status">Starting the delivery…</p>}
              </section>
            )}

            {session && isDrafted && session.architecture_only && (
              <ArchitectureSection key={`architecture-${session.session_id}`} structure={session.architecture_structure}
                problems={finishedStatuses.includes(session.status) ? [] : session.problems} />
            )}

            {session && isDrafted && !session.architecture_only && (
              <SpoilerSection key={`requirements-${session.session_id}`} className="requirements-list" label="Drafted requirements"
                testid="requirements"
                heading={<>Drafted requirements ({session.requirements.length})</>}>
                {categories.map(([category, label]) => {
                  const items = session.requirements.filter((item) => item.category === category);
                  return (
                    <div className="requirement-group" key={category}>
                      <h4>{label}</h4>
                      {items.length === 0 ? (
                        <p className="requirement-empty">None yet.</p>
                      ) : (
                        <ul>
                          {items.map((item) => (
                            <li key={item.id}>
                              <div className="requirement-heading">
                                <code>{item.id}</code>
                                <strong>{item.title}</strong>
                                <span className={`priority priority-${item.priority}`}>{item.priority}</span>
                              </div>
                              <p>{item.description}</p>
                              {item.rationale && <small>{item.rationale}</small>}
                              {item.component && (
                                <small className="requirement-component">
                                  Component: {item.component}
                                </small>
                              )}
                            </li>
                          ))}
                        </ul>
                      )}
                    </div>
                  );
                })}
              </SpoilerSection>
            )}

            {session && isDrafted && !session.architecture_only && (
              <ApiModelSection key={`api-${session.session_id}`} api={session.api} problems={session.problems}
                requirements={session.requirements}>
                <p className="api-auth">Language: {session.language ?? "not detected yet"}</p>
              </ApiModelSection>
            )}

            {session && isDrafted && !session.architecture_only && (
              <ArchitectureSection key={`architecture-${session.session_id}`} structure={session.architecture_structure} problems={[]} />
            )}

            {!session && !error && (
              <div className="empty-state">
                <p>{sessionId ? "Loading onboarding…" : "Your onboarding starts here."}</p>
                <span>
                  {sessionId
                    ? "Querying the workflow in Temporal."
                    : "Choose a repository and branch, or retrieve an existing onboarding."}
                </span>
              </div>
            )}

            {(error || session?.error) && (
              <div className="error-state" role="alert">
                <p>{error ? "Something went wrong." : "The last step did not complete."}</p>
                <span>{error || session?.error}</span>
                {canRetry && (
                  <button type="button" onClick={() => void retryTurn()}>
                    {isDrafted ? "Retry this message" : "Retry drafting"}
                  </button>
                )}
                {error && sessionId && (
                  <button type="button" onClick={() => setRefreshKey((value) => value + 1)}>
                    Reload onboarding
                  </button>
                )}
              </div>
            )}
          </div>
        </section>
        {session && (!finished || (session.delivery?.agent_questions.length ?? 0) > 0) && composer}
      </div>
      {session && (
        <ForceDialog open={confirmingForce} review={session.review} busy={submitting}
          what="fix the drafts as the contract and start the delivery"
          onConfirm={() => void finalize(true)} onCancel={() => setConfirmingForce(false)} />
      )}
    </main>
    </RequirementLookupProvider>
  );
}

/** Whether the drafts were written, so that the interview can run. */
function drafted(session: Session) {
  return !session.problems.includes(NOT_DRAFTED);
}
