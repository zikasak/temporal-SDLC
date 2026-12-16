import { useEffect, useRef, useState, type FormEvent } from "react";
import { failure, isObject, readJson } from "./api";
import { chatLink } from "./ChatRequirements";
import {
  DeliveryResults, OpenQuestionsForm, answeredProgress, decidedProgress, deliveryPending, deliveryProgress, retriedProgress,
  type DeliveryProgress, type GenerationStage, type OpenAnswers,
} from "./Delivery";
import { Composer, ComposerActions, ComposerSection } from "./Composer";
import ForkButton from "./ForkButton";
import { onboardingLink, startOnboarding } from "./Onboarding";
import IntakeForm, { type Intake } from "./Intake";
import { AskedQuestions, type Question } from "./Questions";
import RepositoryPicker, { RepositorySummary } from "./RepositoryPicker";
import { SessionDetails } from "./SessionDetails";
import { repositoryCheckout, repositorySelection, selectionInput, type RepositoryCheckout, type RepositorySelection } from "./github";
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

type SessionStatus = "preparing" | "interviewing" | "turn_running" | "finalizing" | "completed" | "failed";
type Category = "functional" | "non_functional" | "technical";
type TaskKind = "new_service" | "api_change" | "bugfix" | "maintenance" | "docs";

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

type RequirementsDocument = {
  document_id: string;
  filename: string;
  size_bytes: number;
  revision: number;
};

type Session = {
  session_id: string;
  status: SessionStatus;
  // An assistant message's questions are answered by the next user message.
  messages: { role: "user" | "assistant"; content: string; questions: Question[] }[];
  requirements: Requirement[];
  // Requirements of the existing service that this change ends.
  retired: Requirement[];
  // Every requirement a mentioned requirement ID can refer to, shown on hover or tap.
  lookup_requirements: LookupRequirement[];
  kind: TaskKind | null;
  // What a maintenance task concerns, once the user said it in the interview: the code's
  // author and the unit tests' author never see each other's files.
  concerns: MaintenanceConcerns | null;
  // The requirements review of a new service, API change or bugfix: the document is
  // written once it finds no contradictions, or when the user continues despite them.
  review: RequirementsReview;
  document: RequirementsDocument | null;
  error: string | null;
  // The top-level task flow the session is a stage of; null for sessions from before.
  task_flow_id: string | null;
  forked_from: { session_id: string; message_index: number } | null;
  repository: RepositorySelection | null;
  checkout: RepositoryCheckout | null;
  // The delivery of a task this session hands over itself, once it has finished.
  delivery: DeliveryProgress | null;
  // The architecture session the session started itself once the document of a new
  // service or an API change was generated; it later starts the API design.
  architecture_session_id: string | null;
  // The chat branch the session (or the one it was forked from) was started from.
  source_chat: { chat_session_id: string; request_id: string; via_fork: boolean } | null;
};

const sessionStatuses: SessionStatus[] = [
  "preparing",
  "interviewing",
  "turn_running",
  "finalizing",
  "completed",
  "failed",
];
const pendingStatuses: SessionStatus[] = ["preparing", "turn_running", "finalizing"];
const categories: [Category, string][] = [
  ["functional", "Functional"],
  ["non_functional", "Non-functional"],
  ["technical", "Technical"],
];
// Kinds that leave the API as it is: the session delivers them without an API design.
const directKinds: TaskKind[] = ["bugfix", "maintenance", "docs"];
const kindLabels: Record<TaskKind, string> = {
  new_service: "New service",
  api_change: "API change",
  bugfix: "Bugfix or other behaviour change without API change",
  maintenance: "Maintenance: tests, refactoring, CI or dependencies",
  docs: "Documentation only",
};
// What a maintenance task concerns, as the interview records it.
type MaintenanceConcerns = "code" | "tests" | "both";
const concernLabels: Record<MaintenanceConcerns, string> = {
  code: "the code, its CI, build or dependencies",
  tests: "the repository's own tests only",
  both: "the code and the repository's own tests",
};
const statusLabels: Record<SessionStatus, string> = {
  preparing: "Checking out repository",
  interviewing: "Interviewing",
  turn_running: "Thinking",
  finalizing: "Writing document",
  completed: "Complete",
  failed: "Failed",
};

function isRequirement(item: unknown): boolean {
  if (typeof item !== "object" || item === null) return false;
  const record = item as Record<string, unknown>;
  return (
    typeof record.id === "string" &&
    categories.some(([category]) => category === record.category) &&
    typeof record.title === "string" &&
    typeof record.description === "string" &&
    typeof record.priority === "string"
  );
}

function sessionRecord(value: unknown): Session {
  const base = baseSessionRecord(value, sessionStatuses, "The backend returned an invalid session.");
  if (
    !Array.isArray(base.requirements) ||
    !base.requirements.every(isRequirement) ||
    !Array.isArray(base.retired) ||
    !base.retired.every(isRequirement)
  ) {
    throw new Error("The backend returned an invalid session.");
  }
  const document =
    "document" in base &&
    typeof base.document === "object" &&
    base.document !== null &&
    "document_id" in base.document &&
    typeof base.document.document_id === "string"
      ? (base.document as RequirementsDocument)
      : null;
  const repository = repositorySelection("repository" in base ? base.repository : null);
  const delivery = "delivery" in base ? base.delivery : null;
  return {
    delivery: typeof delivery === "object" && delivery !== null
      ? deliveryProgress(delivery as Record<string, unknown>, repository) : null,
    session_id: base.session_id,
    status: base.status as SessionStatus,
    messages: sessionMessages(base),
    requirements: base.requirements as Requirement[],
    retired: base.retired as Requirement[],
    lookup_requirements: lookupRequirements(base),
    kind: "kind" in base && typeof base.kind === "string" && base.kind in kindLabels
      ? (base.kind as TaskKind)
      : null,
    concerns: "concerns" in base && typeof base.concerns === "string" && base.concerns in concernLabels
      ? (base.concerns as MaintenanceConcerns)
      : null,
    review: requirementsReview("review" in base ? base.review : null),
    document,
    error: "error" in base && typeof base.error === "string" ? base.error : null,
    task_flow_id: taskFlowId(base),
    forked_from: forkedFrom(base),
    repository,
    checkout: repositoryCheckout("checkout" in base ? base.checkout : null),
    architecture_session_id: "architecture_session_id" in base &&
      typeof base.architecture_session_id === "string" ? base.architecture_session_id : null,
    source_chat: sourceChat(base),
  };
}

/** Reads the chat branch a session was started from. */
function sourceChat(value: Record<string, unknown>): Session["source_chat"] {
  const chat = value.source_chat;
  return isObject(chat) && typeof chat.chat_session_id === "string" && typeof chat.request_id === "string"
    ? { chat_session_id: chat.chat_session_id, request_id: chat.request_id, via_fork: chat.via_fork === true }
    : null;
}

export default function Requirements() {
  const [sessionId, setSessionId] = useState(() => urlParam("session_id"));
  const [lookupId, setLookupId] = useState(() => urlParam("session_id"));
  const [refreshKey, setRefreshKey] = useState(0);
  const [session, setSession] = useState<Session | null>(null);
  const [message, setMessage] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [retryingGeneration, setRetryingGeneration] = useState<GenerationStage | null>(null);
  const [error, setError] = useState("");
  const [repositoryChoice, setRepositoryChoice] = useState<RepositorySelection | null>(null);
  const [onboarding, setOnboarding] = useState(false);
  // Whether the warning before continuing despite the requirements review is shown.
  const [confirmingForce, setConfirmingForce] = useState(false);
  const conversation = useRef<HTMLDivElement>(null);
  const chatEnd = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!sessionId) return;

    const controller = new AbortController();
    let timer: number | undefined;
    let designPolls = 15;

    async function poll() {
      try {
        const response = await fetch(
          `/api/requirements/sessions/${encodeURIComponent(sessionId)}`,
          { signal: controller.signal },
        );
        const body = await readJson(response);
        if (controller.signal.aborted) return;
        const record = sessionRecord(body);
        setSession(record);
        setError("");
        // A finished task that designs its API starts its architecture right after the
        // document; sessions finalized before that existed never do, so the wait is bounded.
        const designStarting = record.status === "completed" && record.kind !== null &&
          !directKinds.includes(record.kind) && !record.architecture_session_id && designPolls-- > 0;
        if (pendingStatuses.includes(record.status) || (record.delivery && deliveryPending(record.delivery)) ||
            designStarting) {
          timer = window.setTimeout(poll, 2000);
        }
      } catch (caught) {
        if (controller.signal.aborted) return;
        setError(failure(caught, "Could not retrieve this session."));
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
    rememberSessionId("requirements", id);
  }

  async function post(path: string, body?: unknown) {
    const response = await fetch(`/api/requirements/sessions${path}`, {
      method: "POST",
      ...(body === undefined
        ? {}
        : { headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }),
    });
    const parsed = await readJson(response);
    return parsed;
  }

  async function startSession(intake: Intake) {
    if (!repositoryChoice?.branch) return;
    setSubmitting(true);
    setError("");
    setSession(null);
    try {
      const body = await post("", { repository: selectionInput(repositoryChoice), ...intake });
      if (
        typeof body !== "object" ||
        body === null ||
        !("session_id" in body) ||
        typeof body.session_id !== "string"
      ) {
        throw new Error("The backend did not return a session ID.");
      }
      openSession(body.session_id);
    } catch (caught) {
      setError(failure(caught, "Could not start a session."));
    } finally {
      setSubmitting(false);
    }
  }

  /** Starts onboarding the chosen branch instead and opens it in the Onboarding tab. */
  async function onboard(repository: RepositorySelection) {
    if (!repository.branch) return;
    setOnboarding(true);
    setError("");
    try {
      window.location.assign(onboardingLink(await startOnboarding(repository)));
    } catch (caught) {
      setError(failure(caught, "Could not start the onboarding."));
      setOnboarding(false);
    }
  }

  function sendMessage(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    void sendText();
  }

  /** The kind selector asks the interviewer, by a chat message, to record the chosen kind;
   * the panel shows the kind once the interviewer has recorded it. */
  function chooseKind(kind: TaskKind) {
    if (!session || !(kind in kindLabels) || kind === session.kind) return;
    return sendText(`Set the task kind to ${kind} (${kindLabels[kind]}).`);
  }

  async function sendText(text?: string) {
    const content = (text ?? message).trim();
    if (!session || !content) return;
    const warning = messageWarning(session.review);
    if (warning && !window.confirm(warning)) return;
    setSubmitting(true);
    setError("");
    try {
      await post(`/${encodeURIComponent(session.session_id)}/messages`, { message: content });
      if (text === undefined) setMessage("");
      setSession({
        ...session,
        status: "turn_running",
        error: null,
        messages: [...session.messages, { role: "user", content, questions: [] }],
      });
      setRefreshKey((value) => value + 1);
    } catch (caught) {
      setError(failure(caught, "Could not send the message."));
    } finally {
      setSubmitting(false);
    }
  }

  async function decideFindings(instructions: string | null) {
    if (!session?.delivery) return false;
    setSubmitting(true);
    setError("");
    try {
      const path = `/${encodeURIComponent(session.session_id)}/delivery/findings`;
      await (instructions === null ? post(`${path}/accept`) : post(`${path}/instructions`, { instructions }));
      setSession({ ...session, delivery: decidedProgress(session.delivery, instructions) });
      setRefreshKey((value) => value + 1);
      return true;
    } catch (caught) {
      setError(failure(caught, instructions === null ? "Could not accept the findings." : "Could not send the instructions."));
      return false;
    } finally {
      setSubmitting(false);
    }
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
        ...next,
        status: "turn_running",
        error: null,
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

  async function retryMessage() {
    if (!session || submitting) return;
    setSubmitting(true);
    setError("");
    try {
      await post(`/${encodeURIComponent(session.session_id)}/retry`);
      setSession({ ...session, status: "turn_running", error: null });
      setRefreshKey((value) => value + 1);
    } catch (caught) {
      setError(failure(caught, "Could not retry the message."));
    } finally {
      setSubmitting(false);
    }
  }

  async function updateCheckout() {
    if (!session || submitting) return;
    setSubmitting(true);
    setError("");
    try {
      await post(`/${encodeURIComponent(session.session_id)}/checkout`);
      setSession({ ...session, status: "preparing", error: null });
      setRefreshKey((value) => value + 1);
    } catch (caught) {
      setError(failure(caught, "Could not update the checkout."));
    } finally {
      setSubmitting(false);
    }
  }

  async function generateDocument(force = false) {
    if (!session) return;
    // While the review's questions are open, the document is only written despite them.
    if (!force && session.review.questions_open) {
      setConfirmingForce(true);
      return;
    }
    setSubmitting(true);
    setError("");
    try {
      await post(`/${encodeURIComponent(session.session_id)}/finalize${force ? "?force=true" : ""}`);
      setConfirmingForce(false);
      setSession({ ...session, status: "finalizing", error: null });
      setRefreshKey((value) => value + 1);
    } catch (caught) {
      setError(failure(caught, "Could not generate the document."));
    } finally {
      setSubmitting(false);
    }
  }

  async function retryReview() {
    if (!session || submitting) return;
    setSubmitting(true);
    setError("");
    try {
      await post(`/${encodeURIComponent(session.session_id)}/review/retry`);
      setSession({
        ...session, status: "finalizing", error: null,
        review: { ...session.review, status: "running", error: null },
      });
      setRefreshKey((value) => value + 1);
    } catch (caught) {
      setError(failure(caught, "Could not retry the review round."));
    } finally {
      setSubmitting(false);
    }
  }

  async function retryGeneration(stage: GenerationStage) {
    if (!session?.delivery || submitting || deliveryPending(session.delivery)) return;
    setSubmitting(true);
    setRetryingGeneration(stage);
    setError("");
    try {
      await post(`/${encodeURIComponent(session.session_id)}/generation/retry`, { stage });
      setSession({
        ...session,
        delivery: retriedProgress(session.delivery, stage, Boolean(session.checkout)),
      });
      setRefreshKey((value) => value + 1);
    } catch (caught) {
      setError(failure(caught, "Could not retry this step."));
    } finally {
      setSubmitting(false);
      setRetryingGeneration(null);
    }
  }

  // `draft`: the message the fork's composer starts with, such as the routing's proposals.
  async function forkSession(messageIndex: number, draft = "") {
    if (!session) return;
    setSubmitting(true);
    setError("");
    try {
      const body = await post(`/${encodeURIComponent(session.session_id)}/fork`, {
        message_index: messageIndex,
      });
      if (
        typeof body !== "object" ||
        body === null ||
        !("session_id" in body) ||
        typeof body.session_id !== "string"
      ) {
        throw new Error("The backend did not return a session ID.");
      }
      setSession(null);
      setMessage(draft);
      openSession(body.session_id);
    } catch (caught) {
      setError(failure(caught, "Could not fork the session."));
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

  // Scroll to the latest turn, not past it to the requirements list below.
  useEffect(() => {
    const el = conversation.current;
    const end = chatEnd.current;
    if (el && end) el.scrollTop = Math.max(0, end.offsetTop - el.clientHeight);
  }, [session?.messages.length, session?.status]);

  const unanswered = session?.messages.at(-1)?.role === "user" && session.status === "interviewing";
  const canCompose = session?.status === "interviewing" && !unanswered && !submitting;
  // Questions of the last message are answered with the form, not with a message; only the
  // review's questions can be dropped by writing a message instead. Once the interview is
  // over, such as when the document is written or the delivery runs, they are stale.
  const last = session?.messages.at(-1);
  const asked = session?.status === "interviewing" && last?.role === "assistant" ? last.questions : [];
  // A session that is over takes no more messages, so its answer area shows only the coding
  // agents' open questions, if any.
  const finished = session?.status === "completed" || session?.status === "failed";
  const canMessage = canCompose && (asked.length === 0 || session.review.questions_open);
  const forkedFrom = session?.forked_from ?? null;
  const canFinalize = canCompose && session.kind !== null && session.requirements.length > 0;
  const reviewing = session?.review.status === "running";
  // Continuing despite the review is possible while a round runs, too.
  const canForce = Boolean(session) && !submitting && session!.kind !== null &&
    session!.requirements.length > 0 && !unanswered &&
    (session!.status === "interviewing" || (session!.status === "finalizing" && reviewing));
  const canUpdateCheckout = canCompose && Boolean(session.checkout);
  // The kind can be set or changed until the session is finalized, but not while the
  // interviewer answers a turn.
  const canChooseKind = canCompose;
  const status = error ? "error" : session ? session.status : sessionId ? "loading" : "idle";
  const documentUrl = session
    ? `/api/requirements/sessions/${encodeURIComponent(session.session_id)}/document`
    : "";


  // The answer area: at the bottom under the conversation, or leading the page with the
  // start form while no session is open.
  const composer = (
    <ComposerSection labelledBy="interview-title" session={session?.session_id ?? ""}>
      <h2 id="interview-title" className={session ? "visually-hidden" : "composer-title"}>
        {session ? "Your answer" : "New session"}
      </h2>

      {(session && asked.length > 0) || (session?.delivery?.agent_questions.length ?? 0) > 0 ? (
        <OpenQuestionsForm questions={session && asked.length > 0 ? asked : []}
          questionsKey={session?.messages.length ?? 0}
          questionsDisabled={!(session && asked.length > 0) || !canCompose}
          progress={session?.delivery} submitting={submitting} onSubmit={sendOpenAnswers}
          mentionSession={session?.session_id} />
      ) : null}

      {session ? (!finished && (
        <>
          {asked.length > 0 && session.review.questions_open && (
            <p className="field-hint">
              Or write a message instead of answering: it drops the questions, and the
              next review round starts when you generate the document again.
            </p>
          )}
          <Composer id="requirements-message" message={message} onChange={setMessage}
            mentionSession={session?.session_id}
            disabled={!canMessage} submitting={submitting} sendLabel="Send" onSubmit={sendMessage}
            placeholder={asked.length > 0 && !session.review.questions_open
              ? "Answer the questions above first…"
              : asked.length > 0 ? "Change the requirements instead of answering…"
              : "Answer or add details…"} />
        </>
      )) : (
        !sessionId && (
          <IntakeForm
            repository={<RepositoryPicker value={repositoryChoice} onChange={setRepositoryChoice}
              disabled={submitting || onboarding} required
              onOnboard={(repository) => void onboard(repository)} onboarding={onboarding} />}
            repositoryReady={Boolean(repositoryChoice?.branch)}
            disabled={submitting}
            submitting={submitting}
            onSubmit={(intake) => void startSession(intake)}
          />
        )
      )}
    </ComposerSection>
  );

  return (
    <RequirementLookupProvider requirements={session?.lookup_requirements ?? null}>
    <main className="page-shell">
      <div className={`workspace interview-workspace${session ? "" : " interview-start"}`}>
        {!session && composer}
        <section className="response-panel" aria-labelledby="session-title">
          <div className="response-header">
            <div className="section-heading">
              <h2 id="session-title">Interview</h2>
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
            actions={session && (
              <button
                className="generate-button"
                type="button"
                onClick={() => void generateDocument()}
                disabled={asked.length > 0 && session.review.questions_open ? !canForce : !canFinalize}
              >
                {asked.length > 0 && session.review.questions_open ? "Generate document anyway…"
                  : session.review.status === "contradictions_found" || session.review.status === "failed"
                    ? "Generate document (review again)" : "Generate document"}
              </button>
            )}
            sessions={<>
              {session && (
                <button
                  className="new-conversation"
                  type="button"
                  onClick={() => {
                    setSession(null);
                    setRepositoryChoice(null);
                    setSessionId("");
                    setLookupId("");
                    setMessage("");
                    setError("");
                    rememberSessionId("requirements", "");
                  }}
                >
                  Start a new session
                </button>
              )}
              <form className="lookup-form" onSubmit={retrieveSession}>
                <label htmlFor="session-id">Retrieve by session ID</label>
                <div className="lookup-controls">
                  <input
                    id="session-id"
                    value={lookupId}
                    onChange={(event) => setLookupId(event.target.value)}
                    placeholder="requirements-session-..."
                    disabled={submitting}
                  />
                  <button type="submit" disabled={submitting || !lookupId.trim()}>
                    Find
                  </button>
                </div>
              </form>
            </>} />

          <SessionDetails show={Boolean(session || sessionId || submitting)}>
          <RepositorySummary repository={session?.repository ?? (submitting && !session ? repositoryChoice : null)}
            checkout={session?.checkout} onUpdate={canUpdateCheckout ? updateCheckout : undefined} />

          {sessionId && (
            <p className="request-id">
              Session ID <code>{sessionId}</code>
            </p>
          )}

          {session && (
            <p className="request-id">
              <label htmlFor="requirements-task-kind">Task kind</label>{" "}
              <select id="requirements-task-kind" aria-label="Task kind"
                value={session.kind ?? ""} disabled={!canChooseKind}
                onChange={(event) => void chooseKind(event.target.value as TaskKind)}>
                {session.kind === null && <option value="" disabled>Not set yet</option>}
                {(Object.keys(kindLabels) as TaskKind[]).map((kind) => (
                  <option key={kind} value={kind}>{kindLabels[kind]}</option>
                ))}
              </select>
            </p>
          )}

          {session?.kind === "maintenance" && (
            <p className="request-id">
              Concerns: {session.concerns ? concernLabels[session.concerns] : "not set yet; the interview asks"}
            </p>
          )}

          {session?.task_flow_id && (
            <p className="request-id">
              Part of a task flow:{" "}
              <a href={flowStepsLink(session.task_flow_id)}>show all its steps</a>
            </p>
          )}

          {session?.task_flow_id && <SessionDeleteTaskFlow taskFlowId={session.task_flow_id} />}

          {session?.source_chat && (
            <p className="request-id">
              {session.source_chat.via_fork
                ? "A fork of a session started from a chat: "
                : "Started from a chat: "}
              <a href={chatLink(session.source_chat.request_id)}>open the chat</a>
            </p>
          )}

          {forkedFrom && (
            <p className="fork-note">
              Forked after message {forkedFrom.message_index + 1} of another session.
              <button
                type="button"
                onClick={() => {
                  setSession(null);
                  openSession(forkedFrom.session_id);
                }}
              >
                Open the original
              </button>
            </p>
          )}
          </SessionDetails>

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
                    <ForkButton
                      role={item.role}
                      disabled={submitting}
                      onFork={() => void forkSession(index)}
                    />
                  </li>
                ))}
              </ol>
            )}

            {session && (
              <ReviewPanel review={session.review} disabled={submitting}
                onRetry={() => void retryReview()}
                onForce={canForce ? () => setConfirmingForce(true) : undefined} />
            )}

            {session && pendingStatuses.includes(session.status) && (
              <div className="pending-answer" role="status">
                <span className="loading-line" aria-hidden="true" />
                <p>
                  {session.status === "finalizing" && reviewing
                    ? "Reviewing the requirements…"
                    : session.status === "finalizing"
                    ? "Writing the requirements document…"
                    : session.status === "preparing"
                      ? "Checking out the repository…"
                      : "Waiting for the analyst…"}
                </p>
              </div>
            )}

            <div ref={chatEnd} aria-hidden="true" />

            {session && (session.document || session.delivery) && (
              <section className="generated-documents" aria-label="Requirements document">
                {session.document ? (
                  <>
                    <h3>Requirements document</h3>
                    <ul>
                      <li>
                        <a href={documentUrl} download={session.document.filename}>
                          {session.document.filename}
                        </a>
                        <span>revision {session.document.revision}</span>
                      </li>
                    </ul>
                  </>
                ) : (
                  // A fix flow of a closed delivery has no document: only its delivery,
                  // which pushes to a new branch and opens a new pull request.
                  <h3>Fix round on a new branch</h3>
                )}
                {session.architecture_session_id && (
                  <a className="next-step"
                    href={`?mode=architecture&session_id=${encodeURIComponent(session.architecture_session_id)}`}>
                    Continue with the architecture →
                  </a>
                )}
                {session.delivery && (
                  <DeliveryResults progress={session.delivery} kind={session.kind} retrying={retryingGeneration}
                    documentation={session.kind === "docs"}
                    disabled={submitting || deliveryPending(session.delivery)}
                    onRetry={(stage) => void retryGeneration(stage)}
                    onFindings={decideFindings}
                    onRephrase={session.messages.length > 0
                      ? (draft) => void forkSession(session.messages.length - 1, draft)
                      : undefined} />
                )}
              </section>
            )}

            {session && (
              <SpoilerSection key={`requirements-${session.session_id}`} className="requirements-list" label="Requirements gathered"
                testid="requirements"
                heading={<>Requirements gathered ({session.requirements.length})</>}>
                {categories.map(([category, label]) => {
                  const items = session.requirements.filter(
                    (item) => item.category === category,
                  );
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
                                <span className={`priority priority-${item.priority}`}>
                                  {item.priority}
                                </span>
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
                {session.retired.length > 0 && (
                  <div className="requirement-group">
                    <h4>Retired from the existing service</h4>
                    <ul>
                      {session.retired.map((item) => (
                        <li key={item.id}>
                          <div className="requirement-heading">
                            <code>{item.id}</code>
                            <strong>{item.title}</strong>
                          </div>
                          <p>{item.description}</p>
                        </li>
                      ))}
                    </ul>
                  </div>
                )}
              </SpoilerSection>
            )}

            {!session && !error && (
              <div className="empty-state">
                <p>{sessionId ? "Loading session…" : "Your interview starts here."}</p>
                <span>
                  {sessionId
                    ? "Querying the workflow in Temporal."
                    : "Start a session or retrieve an existing one."}
                </span>
              </div>
            )}

            {(error || session?.error) && (
              <div className="error-state" role="alert">
                <p>{error ? "Something went wrong." : "The last step did not complete."}</p>
                <span>{error || session?.error}</span>
                {unanswered && !submitting && (
                  <button type="button" onClick={retryMessage}>Retry this message</button>
                )}
                {error && sessionId && (
                  <button type="button" onClick={() => setRefreshKey((value) => value + 1)}>
                    Reload session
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
          what="write the requirements document and start the next stage"
          onConfirm={() => void generateDocument(true)} onCancel={() => setConfirmingForce(false)} />
      )}
    </main>
    </RequirementLookupProvider>
  );
}
