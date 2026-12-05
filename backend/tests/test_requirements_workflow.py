import asyncio
import uuid
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any

import pytest
from temporalio import activity, workflow
from temporalio.exceptions import ApplicationError
from temporalio.client import (
    WorkflowExecutionStatus, WorkflowUpdateFailedError, WorkflowUpdateStage,
)
from temporalio.testing import ActivityEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from app.api_design.models import ApiDesignState
from app.architecture.models import ArchitectureResult, ArchitectureState
from app.conversations.models import ConversationMessage
from app.requirements import service
from app.llm.questions import MAX_OPTIONS
from app.requirements.models import CHANGE_KINDS, DIRECT_KINDS, RequirementsState
from app.requirements.prompt import KIND_QUESTION, kind_selector_choice
from app.temporal import sessions
from app.temporal.sessions import InvalidForkPoint
from app.temporal import workflows as session_workflows
from app.temporal.workflows import RequirementsWorkflow
from app.tasks import service as task_service
from app.tasks.models import TaskFlowState, stages_for
from app.temporal.execution_fields import FLOW_STATE_ATTRIBUTE
from app.tasks.workflows import TaskWorkflow
from tests.pipeline import abandoned

TASK_QUEUE = "requirements-test"
# How long a session waits for the user before it expires, in the tests that let it.
IDLE_TIMEOUT = timedelta(seconds=1.5)
DOCUMENT = {"document_id": "0" * 32, "filename": "requirements.md",
            "content_type": "text/markdown", "size_bytes": 10, "revision": 1}


class FakeActivities:
    def __init__(self) -> None:
        self.release_turn = asyncio.Event()
        self.release_turn.set()
        self.documents: list[str] = []
        self.fail_turn = False
        # The kind the model records on its next turn, when any, and what a maintenance
        # task concerns as the user said it.
        self.kind: str | None = "new_service"
        self.concerns: str | None = "code"
        self.checkouts: list[str] = []
        self.registered: list[str] = []
        self.turns = 0

    @activity.defn(name="checkout_repository")
    async def checkout_repository(self, session_id: str, repository: dict[str, Any]) -> dict[str, Any]:
        self.checkouts.append(session_id)
        return {"commit": "1" * 40}

    @activity.defn(name="requirements_turn")
    async def requirements_turn(
        self, messages: list[dict[str, Any]], requirements: list[dict[str, Any]],
        kind: str | None, retired: list[dict[str, Any]], concerns: str | None = None,
    ) -> dict[str, Any]:
        self.turns += 1
        await self.release_turn.wait()
        if self.fail_turn:
            raise ApplicationError("model unavailable", non_retryable=True)
        number = len(requirements) + 1
        return {
            "reply": f"Question {number}?",
            "requirements": [*requirements, {
                "id": f"FR-{number}", "category": "functional",
                # An answer to the opening question is titled by its answer.
                "title": messages[-1]["content"].split("→ ")[-1], "description": "D",
                "priority": "must",
            }],
            "kind": self.kind or kind,
            "retired": retired,
            "concerns": (self.concerns or concerns) if (self.kind or kind) == "maintenance"
            else None,
        }

    @activity.defn(name="write_requirements_document")
    async def write_requirements_document(
        self, session_id: str, messages: list[dict[str, Any]],
        requirements: list[dict[str, Any]], retired: list[dict[str, Any]],
    ) -> dict[str, Any]:
        self.documents.append(session_id)
        return DOCUMENT

    @activity.defn(name="read_requirements_document")
    async def read_requirements_document(self, session_id: str, document_id: str) -> str:
        return "# Requirements"

    @activity.defn(name="register_session")
    async def register_session(self, session_id: str) -> None:
        self.registered.append(session_id)


# The API designs the sessions started, by ID, with what they were started from.
designs: dict[str, ApiDesignState] = {}


@workflow.defn(name="ApiDesignWorkflow", sandboxed=False)
class FakeApiDesign:
    """Finalized and delivered at once: it returns its document, as a delivered design does."""

    @workflow.run
    async def run(self, state: ApiDesignState) -> dict[str, Any]:
        designs[workflow.info().workflow_id] = state
        return DOCUMENT


# The API design each architecture session handed on, by the architecture session's ID.
architectures: dict[str, str] = {}


@workflow.defn(name="ArchitectureWorkflow", sandboxed=False)
class FakeArchitecture:
    """Hands the requirements' API design on at once, as a skipped session does."""

    @workflow.run
    async def run(self, state: ArchitectureState) -> ArchitectureResult:
        design_id = f"api-design-session-{workflow.uuid4().hex}"
        architectures[workflow.info().workflow_id] = design_id
        assert state.design is not None  # handed over with the requirements' design
        return ArchitectureResult(api_design_session_id=design_id, design=state.design)


@pytest.fixture
def env(time_skipping_server):
    return time_skipping_server


@pytest.fixture
def server(temporal_server):
    """The dev server, for children started with the repository's search attributes,
    which the time-skipping one does not know."""
    return temporal_server


@asynccontextmanager
async def workers(env, **options):
    activities = FakeActivities()
    async with Worker(
        env.client, task_queue=TASK_QUEUE,
        # Sessions started from a task or forked are stages of a task flow.
        workflows=[TaskWorkflow, RequirementsWorkflow, FakeApiDesign, FakeArchitecture],
        activities=[activities.requirements_turn, activities.write_requirements_document,
                    activities.checkout_repository, activities.read_requirements_document,
                    activities.register_session],
        **options,
    ):
        yield activities


@pytest.fixture
async def worker(env):
    async with workers(env) as activities:
        yield activities


@pytest.fixture
async def live(server):
    async with workers(server) as activities:
        yield activities


@pytest.fixture
async def idle(server, monkeypatch):
    """Workers on the dev server, whose sessions expire after IDLE_TIMEOUT. A session that
    expires with nothing delivered ends by asking the server to cancel it, and a
    time-skipping server skipping past the idle timeout with `env.sleep` can hang on that
    request until the call fails, so the expiry is waited for in real time instead. The
    workflows run unsandboxed so that they read the shortened timeout."""
    monkeypatch.setattr(session_workflows, "SESSION_IDLE_TIMEOUT", IDLE_TIMEOUT)
    async with workers(server, workflow_runner=UnsandboxedWorkflowRunner()) as activities:
        yield activities


def opening_answer(answer: str) -> str:
    """The user message that answers the opening question with `answer`."""
    return f"What kind of task is this?\n→ {answer}"


async def start(env, state: RequirementsState | None = None):
    return await env.client.start_workflow(
        RequirementsWorkflow.run, state,
        id=f"requirements-session-{uuid.uuid4().hex}", task_queue=TASK_QUEUE,
    )


async def wait_for_status(handle, status: str) -> RequirementsState:
    for _ in range(100):
        state = await handle.query(RequirementsWorkflow.get_state)
        if state.status == status:
            return state
        await asyncio.sleep(0.05)
    raise AssertionError(f"status never became {status}")


def serve_from(env, monkeypatch):
    """Have the service and the session helpers reach `env`'s server."""
    async def connect():
        return env.client

    monkeypatch.setattr(service, "connect_temporal", connect)
    monkeypatch.setattr(sessions, "connect_temporal", connect)
    monkeypatch.setattr(task_service, "connect_temporal", connect)
    monkeypatch.setattr(service, "TASK_QUEUE", TASK_QUEUE)


@pytest.fixture
def temporal(env, monkeypatch):
    serve_from(env, monkeypatch)


@pytest.fixture
def live_temporal(server, monkeypatch):
    """The service on the dev server: sessions started with a repository carry its search
    attributes, which the time-skipping server does not know."""
    serve_from(server, monkeypatch)


async def test_interview_and_finalize(env, worker):
    handle = await start(env)
    state = await handle.query(RequirementsWorkflow.get_state)
    assert state.status == "interviewing" and state.messages[0]["role"] == "assistant"
    assert state.repository is None

    assert state.messages[0].get("questions", [])[0]["question"] == "What kind of task is this?"

    with pytest.raises(WorkflowUpdateFailedError):
        await handle.execute_update(RequirementsWorkflow.finalize)
    # The opening question is answered, not talked past.
    with pytest.raises(WorkflowUpdateFailedError) as refused:
        await handle.execute_update(RequirementsWorkflow.send_message, "Book rooms")
    assert "Answer the analyst's questions first" in str(refused.value.cause)
    for answers in ([], ["A", "B"], ["   "]):
        with pytest.raises(WorkflowUpdateFailedError):
            await handle.execute_update(RequirementsWorkflow.answer_questions, answers)

    await handle.execute_update(RequirementsWorkflow.answer_questions, ["  Book rooms  "])
    state: RequirementsState = await handle.query(RequirementsWorkflow.get_state)
    assert [item["role"] for item in state.messages] == ["assistant", "user", "assistant"]
    assert state.messages[1]["content"] == opening_answer("Book rooms")
    with pytest.raises(WorkflowUpdateFailedError):
        await handle.execute_update(RequirementsWorkflow.answer_questions, ["Again"])
    assert state.requirements[0]["id"] == "FR-1"
    assert state.status == "interviewing"

    await handle.execute_update(RequirementsWorkflow.finalize)
    # Without a repository no part of the flow starts, so nothing is delivered.
    await abandoned(handle)
    assert worker.documents == [handle.id]
    state = await handle.query(RequirementsWorkflow.get_state)
    assert state.status == "completed" and state.document == DOCUMENT


async def test_rejects_message_while_turn_running(env, worker):
    handle = await start(env)
    worker.release_turn.clear()
    first = await handle.start_update(
        RequirementsWorkflow.answer_questions, ["First"],
        wait_for_stage=WorkflowUpdateStage.ACCEPTED,
    )
    with pytest.raises(WorkflowUpdateFailedError):
        await handle.execute_update(RequirementsWorkflow.send_message, "Second")
    with pytest.raises(WorkflowUpdateFailedError):
        await handle.execute_update(RequirementsWorkflow.send_message, "   ")
    worker.release_turn.set()
    await first.result()
    state = await handle.query(RequirementsWorkflow.get_state)
    assert ([item["content"] for item in state.messages if item["role"] == "user"]
            == [opening_answer("First")])
    await handle.terminate()


async def test_failed_turn_keeps_message_and_can_retry(env, worker):
    handle = await start(env)
    worker.fail_turn = True
    await handle.execute_update(RequirementsWorkflow.answer_questions, ["Book rooms"])
    state = await handle.query(RequirementsWorkflow.get_state)
    assert ([item["content"] for item in state.messages if item["role"] == "user"]
            == [opening_answer("Book rooms")])
    assert state.error and state.status == "interviewing"
    with pytest.raises(WorkflowUpdateFailedError):
        await handle.execute_update(RequirementsWorkflow.send_message, "Another message")
    worker.fail_turn = False
    await handle.execute_update(RequirementsWorkflow.retry_message)
    state = await handle.query(RequirementsWorkflow.get_state)
    assert [item["role"] for item in state.messages] == ["assistant", "user", "assistant"]
    assert state.requirements[0]["title"] == "Book rooms" and state.error is None
    await handle.terminate()


async def test_answer_in_the_first_task_runs_one_turn(server):
    """An answer the server hands over with the session's start, as when its worker is
    slow to pick the session up, is answered by the update alone."""
    handle = await start(server)
    answered = asyncio.create_task(
        handle.execute_update(RequirementsWorkflow.answer_questions, ["Book rooms"]))
    # No worker polls yet, so the update waits with the start for the first task.
    await asyncio.sleep(0.5)
    async with workers(server) as activities:
        await answered
        state = await wait_for_status(handle, "interviewing")
        await handle.terminate()
    assert [item["role"] for item in state.messages] == ["assistant", "user", "assistant"]
    assert activities.turns == 1


async def test_idle_session_auto_finalizes(server, idle):
    handle = await start(server)
    await handle.execute_update(RequirementsWorkflow.answer_questions, ["Book rooms"])
    await abandoned(handle)
    assert (await handle.query(RequirementsWorkflow.get_state)).document == DOCUMENT


async def test_finalized_session_starts_its_api_design(server, live, repository_selection):
    handle = await start(server, RequirementsState(messages=[
        {"role": "assistant", "content": "Hello"}], repository=repository_selection))
    await wait_for_status(handle, "interviewing")
    await handle.execute_update(RequirementsWorkflow.send_message, "Book rooms")
    await handle.execute_update(RequirementsWorkflow.finalize)

    # A new service's architecture is designed first; it hands the task on to the design.
    for _ in range(100):
        state = await handle.query(RequirementsWorkflow.get_state)
        if architectures.get(state.architecture_session_id) in designs:
            break
        await asyncio.sleep(0.05)
    architecture_id = state.architecture_session_id
    assert architecture_id and architecture_id.startswith("architecture-session-")
    design_id = architectures[architecture_id]
    design = designs[design_id]
    assert design.source_session_id == handle.id
    assert design.requirements_document == "# Requirements"
    assert design.requirements == state.requirements and design.kind == "new_service"
    assert design.repository == repository_selection
    assert live.registered == [architecture_id, design_id]
    description = await server.client.get_workflow_handle(design_id).describe()
    assert description.parent_id == handle.id
    # The design was delivered, and the flow ends with it.
    assert await handle.result() == DOCUMENT


# The architecture sessions of the task flow below, by ID: whether each has started.
held_architectures: dict[str, bool] = {}


@workflow.defn(name="ArchitectureWorkflow", sandboxed=False)
class HeldArchitecture:
    """Started by its task flow, it works until `finish`, then hands nothing on."""

    def __init__(self) -> None:
        self.started = False
        self.finished = False

    @workflow.run
    async def run(self, state: ArchitectureState) -> None:
        # Created at finalize without a review, it starts at once.
        self.started = self.started or not state.pending
        await workflow.wait_condition(lambda: self.started)
        held_architectures[workflow.info().workflow_id] = True
        await workflow.wait_condition(lambda: self.finished)

    @workflow.signal
    def start_stage(self, state: Any) -> None:
        self.started = True

    @workflow.signal
    def finish(self) -> None:
        self.finished = True


@workflow.defn(name="ApiDesignWorkflow", sandboxed=False)
class SkippedStage:
    """A pending stage its task flow only ever skips."""

    def __init__(self) -> None:
        self.skipped = False

    @workflow.run
    async def run(self, state: Any) -> None:
        await workflow.wait_condition(lambda: self.skipped)

    @workflow.signal
    def skip_stage(self) -> None:
        self.skipped = True


@workflow.defn(name="DeliveryWorkflow", sandboxed=False)
class SkippedDelivery(SkippedStage):
    @workflow.run
    async def run(self, state: Any) -> None:
        await workflow.wait_condition(lambda: self.skipped)


@activity.defn(name="name_task_flow")
async def name_task_flow(task: str, requirements: list[dict[str, Any]]) -> str:
    return "Book rooms"


async def test_handed_off_session_stays_open_until_its_task_flow_closes(
        server, repository_selection):
    """Retention deletes closed workflows only: a session that closed as soon as it handed
    the task on would be deleted while later stages still run, and could not be opened."""
    activities = FakeActivities()
    queue = f"open-stage-{uuid.uuid4().hex}"
    ids = task_service.new_ids()
    flow_id = ids["task_flow_id"]
    session_id = ids["requirements_session_id"]
    state = TaskFlowState(
        kind="new_service", repository=repository_selection, task="Book rooms",
        name="Book rooms", **{key: value for key, value in ids.items() if key != "task_flow_id"},
        requirements=RequirementsState(messages=[{"role": "assistant", "content": "Hello"}],
                                       repository=repository_selection,
                                       task_flow_id=flow_id))
    async with Worker(
        server.client, task_queue=queue,
        workflows=[TaskWorkflow, RequirementsWorkflow, HeldArchitecture, SkippedStage,
                   SkippedDelivery],
        activities=[activities.requirements_turn, activities.write_requirements_document,
                    activities.checkout_repository, activities.read_requirements_document,
                    activities.register_session, name_task_flow],
    ):
        flow = await server.client.start_workflow(TaskWorkflow.run, state, id=flow_id,
                                                  task_queue=queue)
        session = server.client.get_workflow_handle(session_id)
        for _ in range(100):
            try:
                await wait_for_status(session, "interviewing")
                break
            except Exception:  # noqa: BLE001 - not created yet
                await asyncio.sleep(0.05)
        await session.execute_update(RequirementsWorkflow.send_message, "Book rooms")
        await session.execute_update(RequirementsWorkflow.finalize)
        architecture_id = ids["architecture_session_id"]
        for _ in range(200):
            if held_architectures.get(architecture_id):
                break
            await asyncio.sleep(0.05)
        assert held_architectures.get(architecture_id), "the architecture never started"

        # The session handed the task on, and stays open, listed as completed.
        description = await session.describe()
        assert description.status == WorkflowExecutionStatus.RUNNING
        assert description.typed_search_attributes.get(FLOW_STATE_ATTRIBUTE) == "completed"
        assert (await session.query(RequirementsWorkflow.get_state)).status == "completed"

        # The architecture hands nothing on: the task flow skips the rest and closes, and
        # its session closes with it, with the result it handed on.
        await server.client.get_workflow_handle(architecture_id).signal("finish")
        await abandoned(flow)
        result = await session.result()
        assert result["finalized"] is True and result["kind"] == "new_service"
        assert (await session.describe()).status == WorkflowExecutionStatus.COMPLETED


async def test_expired_session_starts_no_api_design(server, idle, repository_selection):
    handle = await start(server, RequirementsState(messages=[
        {"role": "assistant", "content": "Hello"}], repository=repository_selection))
    await wait_for_status(handle, "interviewing")
    await handle.execute_update(RequirementsWorkflow.send_message, "Book rooms")
    await abandoned(handle)
    state = await handle.query(RequirementsWorkflow.get_state)
    assert state.status == "completed"
    assert state.api_design_session_id is None and idle.registered == []


async def test_kind_must_be_recorded_before_the_document_is_generated(env, worker):
    handle = await start(env)
    worker.kind = None
    await handle.execute_update(RequirementsWorkflow.answer_questions, ["Book rooms"])
    with pytest.raises(WorkflowUpdateFailedError) as refused:
        await handle.execute_update(RequirementsWorkflow.finalize)
    assert "kind of task is not set yet" in str(refused.value.cause)

    worker.kind = "new_service"
    await handle.execute_update(RequirementsWorkflow.send_message, "It is a new service")
    # A later turn that records nothing keeps the kind.
    worker.kind = None
    await handle.execute_update(RequirementsWorkflow.send_message, "Rooms double-book")
    await handle.execute_update(RequirementsWorkflow.finalize)
    await abandoned(handle)
    state = await handle.query(RequirementsWorkflow.get_state)
    assert state.document == DOCUMENT and state.kind == "new_service"


async def test_maintenance_must_say_what_it_concerns_before_the_document_is_generated(
        env, worker):
    handle = await start(env)
    worker.kind, worker.concerns = "maintenance", None
    await handle.execute_update(RequirementsWorkflow.answer_questions, ["Strengthen tests"])
    with pytest.raises(WorkflowUpdateFailedError) as refused:
        await handle.execute_update(RequirementsWorkflow.finalize)
    assert "concerns the code, the repository's own tests or both" in str(
        refused.value.cause)
    # The user says it in a later turn; one that records nothing keeps it.
    worker.concerns = "tests"
    await handle.execute_update(RequirementsWorkflow.send_message, "Only the tests")
    worker.concerns = None
    await handle.execute_update(RequirementsWorkflow.send_message, "Done")
    assert (await handle.query(RequirementsWorkflow.get_state)).concerns == "tests"


async def test_idle_session_without_kind_writes_its_document(server, idle):
    handle = await start(server)
    idle.kind = None
    await handle.execute_update(RequirementsWorkflow.answer_questions, ["Book rooms"])
    await abandoned(handle)
    assert idle.documents == [handle.id]
    state = await handle.query(RequirementsWorkflow.get_state)
    assert state.status == "completed" and state.kind is None
    assert state.document == DOCUMENT and state.api_design_session_id is None


async def test_idle_session_without_requirements_fails(server, idle):
    handle = await start(server)
    await abandoned(handle)
    state = await handle.query(RequirementsWorkflow.get_state)
    assert state.status == "failed"


async def test_session_forked_after_user_message_answers_it(env, worker):
    handle = await start(env, RequirementsState(messages=[
        {"role": "assistant", "content": "Hello"}, {"role": "user", "content": "Book rooms"},
    ]))
    state = await wait_for_status(handle, "interviewing")
    assert [item["role"] for item in state.messages] == ["assistant", "user", "assistant"]
    assert [item["title"] for item in state.requirements] == ["Book rooms"]
    await handle.terminate()


def titles(state: RequirementsState) -> list[str]:
    return [item["title"] for item in state.requirements]


async def start_from_task(env, repository, task: str):
    return env.client.get_workflow_handle(await service.start_session(
        repository=repository, task=task))


async def test_session_starts_from_the_task(server, live, live_temporal, repository_selection):
    live.kind = None
    handle = await start_from_task(server, repository_selection, "  Keep booked rooms  ")
    state = await wait_for_status(handle, "interviewing")
    # What needs to be done is the user's first message, and the analyst answers it at once.
    assert [item["role"] for item in state.messages] == ["assistant", "user", "assistant"]
    # No fixed questions are asked before or at the start of the interview.
    assert not state.messages[0].get("questions")
    assert state.messages[1]["content"] == "Keep booked rooms"
    # The session starts without a kind: the interviewer records it once confirmed.
    assert state.kind is None and titles(state) == ["Keep booked rooms"]
    # The task flow creates only its requirements stage at start.
    flow = await server.client.get_workflow_handle(state.task_flow_id).query(
        "get_state", result_type=TaskFlowState)
    assert list(flow.created) == ["requirements"] and flow.kind is None
    await server.client.get_workflow_handle(state.task_flow_id).terminate()


async def test_fork_keeps_requirements_as_they_were_at_the_message(server, live, live_temporal, repository_selection):
    source = await start_from_task(server, repository_selection, "A")
    # No message is accepted until the repository is checked out.
    assert (await wait_for_status(source, "interviewing")).repository == repository_selection
    await source.execute_update(RequirementsWorkflow.send_message, "B")
    # greeting, A, Question 1?, B, Question 2?

    fork = server.client.get_workflow_handle(await service.fork_session(source.id, 2))
    state = await wait_for_status(fork, "interviewing")
    assert [item["content"] for item in state.messages][2:] == ["Question 1?"]
    assert titles(state) == ["A"]
    assert state.forked_from == {"session_id": source.id, "message_index": 2}
    assert (await service.get_session(fork.id))["repository"] == repository_selection
    # Every session, forks included, works in its own checkout.
    assert live.checkouts == [source.id, fork.id]
    assert state.checkout == {"commit": "1" * 40}

    # Forking after a user message answers it again.
    regenerated = server.client.get_workflow_handle(await service.fork_session(source.id, 3))
    state = await wait_for_status(regenerated, "interviewing")
    assert [item["content"] for item in state.messages][3:] == ["B", "Question 2?"]
    assert titles(state) == ["A", "B"]

    # A fork of a fork reaches back into the source for earlier messages.
    await fork.execute_update(RequirementsWorkflow.send_message, "C")
    state = await fork.query(RequirementsWorkflow.get_state)
    assert titles(state) == ["A", "C"]
    for index, expected in [(0, []), (2, ["A"]), (4, ["A", "C"])]:
        nested = server.client.get_workflow_handle(await service.fork_session(fork.id, index))
        nested_state = await wait_for_status(nested, "interviewing")
        assert titles(nested_state) == expected
        assert nested_state.repository == repository_selection
        await nested.terminate()

    with pytest.raises(InvalidForkPoint):
        await service.fork_session(source.id, 5)
    for handle in (source, fork, regenerated):
        await handle.terminate()


@workflow.defn(name="ContinuingRequirements")
class ContinuingRequirements:
    """Takes one turn per run, continuing as new until it has two answers."""

    @workflow.run
    async def run(self, state: RequirementsState) -> None:
        self.state = state
        state.messages.append({"role": "user", "content": f"Topic {len(state.messages)}"})
        result = await workflow.execute_activity(
            "requirements_turn",
            args=[state.messages, state.requirements, state.kind, state.retired],
            start_to_close_timeout=timedelta(seconds=10),
        )
        state.messages.append({"role": "assistant", "content": result["reply"]})
        state.requirements = result["requirements"]
        if len(state.messages) < 5:
            workflow.continue_as_new(state)

    @workflow.query
    def get_state(self) -> RequirementsState:
        return self.state


async def test_state_at_message_spans_continue_as_new_runs(env, worker, temporal, repository_selection):
    session_id = f"requirements-session-{uuid.uuid4().hex}"
    async with Worker(
        env.client, task_queue="continuing-test", workflows=[ContinuingRequirements],
        activities=[worker.requirements_turn], workflow_runner=UnsandboxedWorkflowRunner(),
    ):
        await env.client.execute_workflow(
            ContinuingRequirements.run,
            RequirementsState(messages=[{"role": "assistant", "content": "Hello"}], repository=repository_selection),
            id=session_id, task_queue="continuing-test",
        )
        state = await env.client.get_workflow_handle(session_id).query("get_state", result_type=RequirementsState)
        assert state.repository == repository_selection
    messages: list[ConversationMessage] = [
        {"role": "assistant", "content": "Hello"},
        {"role": "user", "content": "Topic 1"}, {"role": "assistant", "content": "Question 1?"},
        {"role": "user", "content": "Topic 3"}, {"role": "assistant", "content": "Question 2?"},
    ]
    for index, expected in [(0, []), (2, ["Topic 1"]), (3, ["Topic 1"]),
                            (4, ["Topic 1", "Topic 3"])]:
        requirements = await sessions.state_at_message(
            session_id, messages, index, input_type=RequirementsState,
            default_input=None, activity="requirements_turn", key="requirements",
        )
        assert [item["title"] for item in requirements] == expected


class InterviewModel:
    """Stands in for the provider; the graph, tools and guardrail stay real."""

    def __init__(self, replies):
        self.replies = iter(replies)
        self.requests = []

    def bind_tools(self, tools):
        return self

    async def ainvoke(self, messages, config=None):
        self.requests.append(list(messages))
        return next(self.replies)


ASKED = [{"question": "Which rooms can be booked?", "options": ["Meeting rooms", "Desks"]}]


async def test_interviewer_asks_only_with_the_tool(monkeypatch):
    from langchain_core.messages import AIMessage
    from app.temporal import activities
    from app.temporal.activities import requirements_turn

    model = InterviewModel([
        AIMessage(content="Which rooms can be booked?"),
        AIMessage(content="Noted. Which rooms can be booked?", tool_calls=[
            {"name": "set_task_kind", "args": {"kind": "new_service"}, "id": "kind"},
            {"name": "ask_user", "args": {"questions": ASKED}, "id": "ask"}]),
    ])
    async def get_model(workflow_type):
        assert workflow_type == 'requirements'
        return model
    monkeypatch.setattr(activities, "get_model", get_model)
    opening = {"role": "assistant", "content": "Hi", "questions": [
        {"question": "What kind of task is this?", "options": ["A new service", "Docs"]}]}
    result = await ActivityEnvironment().run(
        requirements_turn, [opening, {"role": "user", "content": "A new service"}], [])
    # The reply that asked in its text was sent back, and the turn ended with ask_user.
    assert len(model.requests) == 2
    assert "only answer questions asked with the ask_user tool" in model.requests[1][-1].content
    # The model reads back what the earlier message asked with ask_user.
    assert "What kind of task is this? (options: A new service; Docs)" in model.requests[0][1].content
    assert result["reply"] == "Noted." and result["questions"] == ASKED
    assert result["kind"] == "new_service"

    model.replies = iter([AIMessage(content="Who books them?")] * 3)
    with pytest.raises(ApplicationError, match="instead of with ask_user"):
        await ActivityEnvironment().run(
            requirements_turn, [opening, {"role": "user", "content": "A new service"}], [])


async def test_turns_continue_the_saved_provider_conversation(monkeypatch, conversation_storage):
    """Providers other than Claude get back the tool calls and results of earlier turns,
    which the session's own messages leave out, on any worker."""
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
    from app.temporal import activities
    from app.temporal.activities import requirements_turn

    first = InterviewModel([
        AIMessage(content="", tool_calls=[
            {"name": "set_task_kind", "args": {"kind": "new_service"}, "id": "kind"}]),
        AIMessage(content="Tell me about the rooms."),
    ])
    second = InterviewModel([AIMessage(content="Noted.")])
    models = iter([first, second])

    async def get_model(workflow_type):
        return next(models)
    monkeypatch.setattr(activities, "get_model", get_model)
    opening = {"role": "assistant", "content": "Hi"}
    turn = [opening, {"role": "user", "content": "A new service"}]
    await ActivityEnvironment().run(requirements_turn, turn, [])
    await ActivityEnvironment().run(
        requirements_turn,
        [*turn, {"role": "assistant", "content": "Tell me about the rooms."},
         {"role": "user", "content": "Meeting rooms"}], [])

    [request] = second.requests
    # The first turn's whole exchange, as the provider saw it, then the new message.
    seen = len(first.requests[1])
    assert request[1:seen] == first.requests[1][1:]
    assert request[seen].text == "Tell me about the rooms."
    assert any(isinstance(message, ToolMessage) and message.tool_call_id == "kind"
               for message in request)
    assert isinstance(request[-1], HumanMessage)
    assert request[-1].content.startswith("Meeting rooms")


def test_maintenance_is_delivered_straight_after_its_review_without_joining_the_contract():
    assert stages_for("maintenance") == ("requirements", "review", "delivery")
    assert kind_selector_choice(
        "Set the task kind to maintenance (Maintenance: tests, refactoring, CI or "
        "dependencies).") == "maintenance"
    assert "maintenance" in DIRECT_KINDS and "maintenance" not in CHANGE_KINDS
    assert len(KIND_QUESTION["options"]) <= MAX_OPTIONS
