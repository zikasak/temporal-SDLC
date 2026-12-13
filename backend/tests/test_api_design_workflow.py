# Assertions read optional fields directly: a None there fails the test anyway.
# pyright: reportOptionalSubscript=false
import asyncio
import uuid
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from temporalio import activity
from temporalio.client import WorkflowUpdateFailedError, WorkflowUpdateStage
from temporalio.exceptions import ApplicationError
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner, Worker

from app.api.routes.api_design import router
from app.api_design import service
from app.api_design.models import ApiDesignState, empty_api
from app.api_design.source import design_state
from app.api_design.prompt import OPENING_FALLBACK, OPENING_QUESTIONS
from app.delivery import service as delivery_service
from app.delivery.models import DeliveryProgress, delivery_id
from app.delivery.workflows import DeliveryWorkflow
from app.requirements.document import render_requirements_markdown
from app.requirements.models import Requirement, RequirementsState
from app.tasks.workflows import TaskWorkflow
from app.temporal import sessions
from app.temporal import workflows as session_workflows
from app.temporal.workflows import ApiDesignWorkflow
from tests.pipeline import (
    CODE, FakeCodegenWorkflow, FakeStages, abandoned, finished, legacy_patch_markers, patch_ids,
    stage_workers,
)

TASK_QUEUE = "api-design-test"
# How long a session waits for the user before it expires, in the tests that let it.
IDLE_TIMEOUT = timedelta(seconds=1.5)
DOCUMENT = {"document_id": "0" * 32, "filename": "openapi.yaml",
            "content_type": "application/yaml", "size_bytes": 10, "revision": 1}


def endpoint(path: str, response_schema: str | None = None) -> dict[str, Any]:
    return {
        "method": "GET", "path": path, "summary": "S", "description": "", "tag": "",
        "parameters": [], "request_schema": None, "response_status": 200,
        "response_schema": response_schema, "response_array": False,
        "error_statuses": [], "requirement_ids": [],
    }


class FakeActivities(FakeStages):
    def __init__(self) -> None:
        super().__init__()
        self.release_turn = asyncio.Event()
        self.release_turn.set()
        self.fail_draft = False
        self.fail_turn = False
        self.draft_endpoints: list[dict[str, Any]] = []
        # What writing the OpenAPI document fails with, when it does.
        self.document_error: ApplicationError | None = None
        self.documents: list[str] = []
        # The language the model records on its next turn, when any.
        self.language: str | None = None
        # What the contract files of the session's own checkout hold.
        self.repository_contract: dict[str, Any] | None = None

    @activity.defn(name="read_repository_contract")
    async def read_repository_contract(self, session_id: str) -> dict[str, Any]:
        if self.repository_contract is None:
            raise ApplicationError("no contract", type="ContractError", non_retryable=True)
        return self.repository_contract

    @activity.defn(name="api_design_turn")
    async def api_design_turn(self, state: ApiDesignState) -> dict[str, Any]:
        await self.release_turn.wait()
        self.turns += 1
        api: dict[str, Any] = dict(state.api)
        if not state.messages:
            if self.fail_draft:
                raise ApplicationError("no model", non_retryable=True)
            api["endpoints"] = [*api["endpoints"], *self.draft_endpoints]
            return {"reply": "Draft ready. Who calls the API?", "api": api,
                    "language": state.language}
        # Each message becomes an endpoint path, e.g. "/rooms".
        if self.fail_turn:
            raise ApplicationError("model unavailable", non_retryable=True)
        api["endpoints"] = [*api["endpoints"], endpoint(state.messages[-1]["content"])]
        return {"reply": "Recorded.", "api": api, "language": self.language or state.language}

    @activity.defn(name="write_openapi_document")
    async def write_openapi_document(self, session_id: str, api: dict[str, Any]
                                     ) -> dict[str, Any]:
        self.documents.append(session_id)
        if self.document_error:
            raise self.document_error
        return DOCUMENT


@pytest.fixture
def env(time_skipping_server):
    return time_skipping_server


@pytest.fixture
def server(temporal_server):
    """The dev server, for sessions that start their deliveries and forks with the
    repository's search attributes, which the time-skipping one does not know."""
    return temporal_server


@asynccontextmanager
async def workers(env, **options):
    activities = FakeActivities()
    async with Worker(
        env.client, task_queue=TASK_QUEUE,
        # A fork is the first stage of a task flow of its own.
        workflows=[TaskWorkflow, ApiDesignWorkflow, DeliveryWorkflow],
        activities=[activities.api_design_turn, activities.write_openapi_document,
                    activities.checkout_repository, activities.publish_repository,
                    activities.write_pull_request_text, activities.open_pull_request,
                    activities.read_repository_contract],
        **options,
    ), stage_workers(env, activities):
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


async def start(env, repository=None, language: str | None = "java"):
    state = ApiDesignState(source_session_id="requirements-session-" + "0" * 32,
                           requirements_document="# Requirements", api=empty_api(),
                           language=language, repository=repository)
    return await env.client.start_workflow(
        ApiDesignWorkflow.run, state,
        id=f"api-design-session-{uuid.uuid4().hex}", task_queue=TASK_QUEUE,
    )


async def start_from(env, source: RequirementsState, document: str):
    """The API design that finished requirements session `source`, whose document reads
    `document`, hands its task to."""
    return await env.client.start_workflow(
        ApiDesignWorkflow.run, design_state("requirements-session-" + "0" * 32, source, document),
        id=f"api-design-session-{uuid.uuid4().hex}", task_queue=TASK_QUEUE,
    )


async def test_new_api_design_inherits_the_requirements_repository(env, worker, connected, repository_selection):
    source = RequirementsState(status="completed", document={"document_id": "0" * 32},
                               repository=repository_selection, kind="new_service")
    handle = await start_from(env, source, "# Requirements")
    try:
        state = await wait_for_status(handle, "interviewing")
        assert state.repository == repository_selection and state.kind == "new_service"
        assert (await service.get_session(handle.id))["repository"] == repository_selection
    finally:
        await handle.terminate()


def requirement(number: int, title: str) -> Requirement:
    return {"id": f"FR-{number}", "category": "functional", "title": title,
            "description": "D", "priority": "must"}


@pytest.fixture
def change(repository_selection):
    """A finished requirements session that changes the API of a published service: it
    adds FR-3 and ends FR-2, which one of the service's endpoints is linked to."""
    published = [requirement(1, "Book rooms"), requirement(2, "List rooms by floor")]
    contract = {"language": "java", "requirements": published,
                "requirements_document": render_requirements_markdown(published, "A hotel."),
                "api": {**empty_api(), "endpoints": [
                    {**endpoint("/rooms"), "requirement_ids": ["FR-1", "FR-2"]}]}}
    source = RequirementsState(
        status="completed", document={"document_id": "0" * 32}, kind="api_change",
        repository=repository_selection, requirements=[requirement(3, "Cancel bookings")],
        retired=published[1:], contract=contract,
        # The commit the fake checkout of every session reports.
        contract_commit="1" * 40)
    return source


async def test_api_change_is_designed_from_the_repository_contract(server, live, live_connected, change):
    live.draft_endpoints = [endpoint("/bookings")]
    handle = await start_from(server, change, "# Change")
    state = await wait_for_status(handle, "interviewing")
    # The designer starts from the API and the language the service has, not from nothing.
    assert [item["path"] for item in state.api["endpoints"]] == ["/rooms", "/bookings"]
    assert state.language == "java" and state.change_document == "# Change"
    # What the change ends is gone from the requirements and from the endpoints' links.
    required = [change.contract["requirements"][0], *change.requirements]
    assert state.requirements == required
    assert state.api["endpoints"][0]["requirement_ids"] == ["FR-1"]

    # A fork changes the same service.
    fork = server.client.get_workflow_handle(await service.fork_session(handle.id, 0))
    forked = await wait_for_status(fork, "interviewing")
    assert forked.change_document == "# Change" and forked.api == state.api
    await fork.terminate()

    await handle.execute_update(ApiDesignWorkflow.finalize)
    progress = await delivered(server, handle)
    # The service is built and published with the contract as the change leaves it.
    merged = render_requirements_markdown(required, "A hotel.")
    # Designed without an architecture, it keeps the repository's.
    assert live.contract == {"language": "java", "requirements": required,
                             "requirements_document": merged, "api": state.api,
                             "architecture": None, "architecture_structure": None}
    assert live.published_kind == "api_change"
    assert progress.implementation["context"]["requirements_document"] == merged


@pytest.mark.parametrize("same_contract", [True, False])
async def test_api_change_goes_on_from_a_moved_repository_only_with_the_same_contract(env, worker, connected, change, same_contract):
    # The branch moved between the requirements session's clone and this session's.
    change.contract_commit = "0" * 40
    worker.repository_contract = (
        change.contract if same_contract else {**change.contract, "requirements": []})
    handle = await start_from(env, change, "# Change")
    if same_contract:
        state = await wait_for_status(handle, "interviewing")
        assert state.contract_commit == "1" * 40 and worker.turns == 1
        await handle.terminate()
        return
    await abandoned(handle)
    state = await handle.query(ApiDesignWorkflow.get_state)
    assert state.status == "failed" and "contract is no longer the one" in state.error
    assert worker.turns == 0 and state.messages == []


async def test_repository_is_checked_out_first_and_pushed_once_verified(server, live, live_connected, repository_selection):
    live.release_turn.clear()
    handle = await start(server, repository_selection)
    # Nothing reaches the model, and no message is accepted, before the checkout.
    assert (await handle.query(ApiDesignWorkflow.get_state)).status in {"preparing", "turn_running"}
    live.release_turn.set()
    await wait_for_status(handle, "interviewing")
    assert live.checkouts == [(repository_selection["full_name"], False)]
    await handle.execute_update(ApiDesignWorkflow.send_message, "/rooms")
    live.fail_publication = True
    await handle.execute_update(ApiDesignWorkflow.finalize)
    state = await delivered(server, handle)
    # Both authors are told to work in the repository the session checked out.
    assert state.implementation["context"]["repository"] == repository_selection
    assert state.tests["context"]["repository"] == repository_selection
    assert state.verification["status"] == "passed"
    assert state.publication is None and state.publication_status == "error"
    assert "Permission denied" in (state.publication_error or '')

    # A rejected push is repeated on its own: nothing is generated or verified again.
    live.fail_publication = False
    await service.retry_generation(handle.id, "repository")
    state = await delivered(server, handle)
    assert state.publication["branch"] == "generated/abc" and state.publication_error is None
    assert state.publication_status == "completed" and state.verification["status"] == "passed"
    assert live.published == [(handle.id, repository_selection["full_name"])]
    # The contract the authors worked from is published with their sources.
    built = state.implementation["context"]
    assert live.contract == {
        "language": built["language"], "requirements": built["requirements"],
        "requirements_document": built["requirements_document"], "api": built["api_design"],
        "architecture": None, "architecture_structure": None}
    assert len(live.verified_images) == 1 and len(live.checkouts) == 1
    with pytest.raises(sessions.SessionBusy):
        await service.retry_generation(handle.id, "repository")


async def test_histories_recorded_with_the_removed_patches_still_replay(
        server, live, live_connected, monkeypatch, repository_selection):
    """Sessions recorded while the patches were in use hold their markers, such as the
    one of the repository checkout."""
    with legacy_patch_markers(monkeypatch):
        handle = await start(server, repository_selection)
        await wait_for_status(handle, "interviewing")
        await handle.execute_update(ApiDesignWorkflow.send_message, "/rooms")
        await handle.execute_update(ApiDesignWorkflow.finalize)
        state = await delivered(server, handle)
        assert state.publication_status == "completed" and live.checkouts
        history = await handle.fetch_history()
        delivery_history = await delivery(server, handle).fetch_history()
    assert "repository-checkout" in patch_ids(history)
    await Replayer(workflows=[ApiDesignWorkflow]).replay_workflow(history)
    await Replayer(workflows=[DeliveryWorkflow]).replay_workflow(delivery_history)


async def test_session_fails_without_a_model_turn_when_checkout_fails(env, worker, repository_selection):
    worker.fail_checkout = True
    handle = await start(env, repository_selection)
    await abandoned(handle)
    state = await handle.query(ApiDesignWorkflow.get_state)
    assert state.status == "failed" and "could not be checked out" in state.error
    assert worker.turns == 0 and state.messages == []


def delivery(env, handle) -> Any:
    """The session's delivery; without a run it follows the latest manual retry."""
    return env.client.get_workflow_handle(delivery_id(handle.id), result_type=DeliveryProgress)


async def delivered(env, handle) -> DeliveryProgress:
    progress = await finished(env, handle.id)
    # The session stays open while its delivery does.
    assert (await handle.query(ApiDesignWorkflow.get_state)).document == DOCUMENT
    return progress


async def progress(env, handle) -> DeliveryProgress:
    return (await delivery(env, handle).query(DeliveryWorkflow.get_state)).progress


def serve_from(env, monkeypatch):
    """Point the session services at `env`'s server."""
    async def connect():
        return env.client

    for module in (service, delivery_service, sessions):
        monkeypatch.setattr(module, "connect_temporal", connect)
    monkeypatch.setattr(service, "TASK_QUEUE", TASK_QUEUE)


@pytest.fixture
def connected(env, monkeypatch):
    serve_from(env, monkeypatch)


@pytest.fixture
def live_connected(server, monkeypatch):
    serve_from(server, monkeypatch)


async def wait_for_status(handle, status: str) -> ApiDesignState:
    for _ in range(100):
        state = await handle.query(ApiDesignWorkflow.get_state)
        if state.status == status:
            return state
        await asyncio.sleep(0.05)
    raise AssertionError(f"status never became {status}")


async def test_draft_discuss_and_finalize(env, worker):
    worker.draft_endpoints = [endpoint("/rooms", "Room")]
    handle = await start(env)
    state = await wait_for_status(handle, "interviewing")
    assert state.messages == [{"role": "assistant", "content": "Draft ready. Who calls the API?"}]
    assert state.api["endpoints"][0]["path"] == "/rooms"

    # The draft refers to a schema nobody recorded, so finalizing is refused.
    with pytest.raises(WorkflowUpdateFailedError) as refused:
        await handle.execute_update(ApiDesignWorkflow.finalize)
    assert "unknown schema Room" in str(refused.value.cause)

    await handle.execute_update(ApiDesignWorkflow.send_message, "  /bookings  ")
    state = await handle.query(ApiDesignWorkflow.get_state)
    assert [item["role"] for item in state.messages] == ["assistant", "user", "assistant"]
    assert state.messages[1]["content"] == "/bookings"
    assert len(state.api["endpoints"]) == 2
    await handle.terminate()


@pytest.mark.parametrize('verification', ['passed', 'error', 'child_error'])
async def test_finalize_writes_document_and_delivers_it(env, worker, verification, connected):
    worker.verification_result = verification
    handle = await start(env)
    await wait_for_status(handle, "interviewing")
    await handle.execute_update(ApiDesignWorkflow.send_message, "/rooms")
    await handle.execute_update(ApiDesignWorkflow.finalize)
    state = await delivered(env, handle)
    assert worker.documents == [handle.id]
    design = await handle.query(ApiDesignWorkflow.get_state)
    assert design.status == "completed" and design.document == DOCUMENT
    assert state.code == CODE and state.code_error is None
    assert state.implementation["image_id"] == "sha256:" + "a" * 64
    assert state.implementation["context"]["requirements_document"] == "# Requirements"
    assert state.implementation["context"]["api_design"]["endpoints"][0]["path"] == "/rooms"
    assert state.tests["image_id"] == "sha256:" + "b" * 64
    assert state.tests_error is None
    assert state.tests["context"] == {
        "requirements": [], "requirements_document": "# Requirements", "api_design": design.api,
        "language": "java",
    }
    assert worker.verification_images == ('sha256:' + 'a' * 64, 'sha256:' + 'b' * 64)
    if verification == 'child_error':
        assert state.verification is None
        assert state.verification_status == 'error'
        assert state.verification_error == (
            'Service verification could not complete. Cause: verification worker failed.')
    else:
        assert state.verification['status'] == verification
        assert state.verification_status == 'completed'
        assert state.verification_error is None

    # The session API reports the design and its delivery as one session.
    response = await service.get_session(handle.id)
    assert response['status'] == 'completed' and response['code'] == CODE
    assert response['verification'] == state.verification
    assert response['verification_status'] == state.verification_status
    assert response['verification_error'] == state.verification_error


async def test_generation_retry_http_validation(env, worker, connected):
    app = FastAPI()
    app.include_router(router, prefix='/api')
    handle = await start(env)
    await wait_for_status(handle, 'interviewing')
    path = f'/api/api-design/sessions/{handle.id}/generation/retry'
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as http:
            for body in ({}, {'stage': 'verification'}):
                response = await http.post(path, json=body)
                assert response.status_code == 422
            response = await http.post(path, json={'stage': 'server'})
            assert response.status_code == 409
            missing = f'/api/api-design/sessions/api-design-session-{uuid.uuid4().hex}/generation/retry'
            response = await http.post(missing, json={'stage': 'tests'})
            assert response.status_code == 404
    finally:
        await handle.terminate()


@pytest.mark.parametrize("error, shown", [
    # The design renders the same way every time, so the user learns what to change.
    (ApplicationError("The document is 2.1 MiB, over the 2.0 MiB limit.", non_retryable=True),
     "The OpenAPI document could not be generated from this design. "
     "Cause: The document is 2.1 MiB, over the 2.0 MiB limit."),
    (ApplicationError("database unavailable"),
     "The OpenAPI document could not be generated. Try again."),
])
async def test_failed_document_says_whether_trying_again_can_help(env, worker, error, shown):
    handle = await start(env)
    await wait_for_status(handle, "interviewing")
    await handle.execute_update(ApiDesignWorkflow.send_message, "/rooms")
    worker.document_error = error
    await handle.execute_update(ApiDesignWorkflow.finalize)
    state = await handle.query(ApiDesignWorkflow.get_state)
    assert state.status == "interviewing" and state.error == shown
    await handle.terminate()


async def test_failed_draft_falls_back_to_opening_question(env, worker):
    worker.fail_draft = True
    handle = await start(env)
    state = await wait_for_status(handle, "interviewing")
    assert state.messages == [{"role": "assistant", "content": OPENING_FALLBACK,
                               "questions": OPENING_QUESTIONS}]
    assert state.error is None
    with pytest.raises(WorkflowUpdateFailedError):
        await handle.execute_update(ApiDesignWorkflow.finalize)
    # Its questions are answered, as the user's next message.
    with pytest.raises(WorkflowUpdateFailedError):
        await handle.execute_update(ApiDesignWorkflow.send_message, "/rooms")
    await handle.execute_update(ApiDesignWorkflow.answer_questions, ["Mobile apps", "/rooms"])
    state = await handle.query(ApiDesignWorkflow.get_state)
    assert state.messages[1] == {
        "role": "user", "content": "Who will call the API?\n→ Mobile apps\n\n"
                                   "How should callers authenticate?\n→ /rooms"}
    await handle.terminate()


async def failed_change_opening(env, worker, connected, change) -> Any:
    worker.fail_draft = True
    handle = await start_from(env, change, "# Change")
    state = await wait_for_status(handle, "interviewing")
    assert state.messages == [] and state.error
    return handle


async def test_failed_change_opening_is_retried_not_disguised_as_a_question(env, worker, connected, change):
    worker.draft_endpoints = [endpoint("/bookings")]
    handle = await failed_change_opening(env, worker, connected, change)
    # Nothing can go on from an opening that failed, least of all the unchanged API.
    for update, *args in ((ApiDesignWorkflow.send_message, "/rooms"),
                          (ApiDesignWorkflow.answer_questions, ["/rooms"]),
                          (ApiDesignWorkflow.finalize,)):
        with pytest.raises(WorkflowUpdateFailedError) as refused:
            await handle.execute_update(update, *args)
        assert "Retry it first" in str(refused.value.cause)
    assert worker.documents == []

    # A retry that fails again can be retried again.
    await handle.execute_update(ApiDesignWorkflow.retry_message)
    state = await handle.query(ApiDesignWorkflow.get_state)
    assert state.status == "interviewing" and state.messages == [] and state.error

    worker.fail_draft = False
    await handle.execute_update(ApiDesignWorkflow.retry_message)
    state = await handle.query(ApiDesignWorkflow.get_state)
    assert state.messages == [{"role": "assistant", "content": "Draft ready. Who calls the API?"}]
    assert state.error is None
    assert [item["path"] for item in state.api["endpoints"]] == ["/rooms", "/bookings"]

    # The opening is answered now, so there is nothing left to retry.
    with pytest.raises(WorkflowUpdateFailedError):
        await handle.execute_update(ApiDesignWorkflow.retry_message)
    await handle.terminate()


async def test_session_with_a_failed_opening_expires_without_a_document(env, worker, connected, change):
    handle = await failed_change_opening(env, worker, connected, change)
    await env.sleep(timedelta(hours=25))
    state = await wait_for_status(handle, "failed")
    assert state.error == "The session expired before the API was complete."
    assert state.document is None and worker.documents == []


async def test_rejects_message_while_turn_running(env, worker):
    handle = await start(env)
    await wait_for_status(handle, "interviewing")
    worker.release_turn.clear()
    first = await handle.start_update(
        ApiDesignWorkflow.send_message, "/first",
        wait_for_stage=WorkflowUpdateStage.ACCEPTED,
    )
    with pytest.raises(WorkflowUpdateFailedError):
        await handle.execute_update(ApiDesignWorkflow.send_message, "/second")
    with pytest.raises(WorkflowUpdateFailedError):
        await handle.execute_update(ApiDesignWorkflow.finalize)
    worker.release_turn.set()
    await first.result()
    state = await handle.query(ApiDesignWorkflow.get_state)
    assert [item["content"] for item in state.messages if item["role"] == "user"] == ["/first"]
    await handle.terminate()


async def test_failed_turn_keeps_message_and_can_retry(env, worker):
    handle = await start(env)
    await wait_for_status(handle, "interviewing")
    worker.fail_turn = True
    await handle.execute_update(ApiDesignWorkflow.send_message, "/rooms")
    state = await handle.query(ApiDesignWorkflow.get_state)
    assert state.messages[-1] == {"role": "user", "content": "/rooms"}
    assert state.error and state.status == "interviewing"
    with pytest.raises(WorkflowUpdateFailedError):
        await handle.execute_update(ApiDesignWorkflow.send_message, "/other")
    worker.fail_turn = False
    await handle.execute_update(ApiDesignWorkflow.retry_message)
    state = await handle.query(ApiDesignWorkflow.get_state)
    assert [item["role"] for item in state.messages] == ["assistant", "user", "assistant"]
    assert state.api["endpoints"][0]["path"] == "/rooms" and state.error is None
    await handle.terminate()


async def test_idle_session_with_complete_api_finalizes(env, worker):
    handle = await start(env)
    await wait_for_status(handle, "interviewing")
    await handle.execute_update(ApiDesignWorkflow.send_message, "/rooms")
    await env.sleep(timedelta(hours=25))
    assert (await delivered(env, handle)).code == CODE


async def test_language_must_be_chosen_before_code_is_generated(env, worker):
    handle = await start(env, language=None)
    await wait_for_status(handle, "interviewing")
    await handle.execute_update(ApiDesignWorkflow.send_message, "/rooms")
    with pytest.raises(WorkflowUpdateFailedError) as refused:
        await handle.execute_update(ApiDesignWorkflow.finalize)
    assert "implementation language is not chosen" in str(refused.value.cause)

    worker.language = "java"
    await handle.execute_update(ApiDesignWorkflow.send_message, "/bookings")
    await handle.execute_update(ApiDesignWorkflow.finalize)
    assert (await delivered(env, handle)).code == CODE
    assert (await handle.query(ApiDesignWorkflow.get_state)).language == "java"
    assert FakeCodegenWorkflow.languages == ["java"]
    assert worker.verified_languages == ["java"]


async def test_idle_session_without_a_language_keeps_the_document_only(env, worker, connected):
    handle = await start(env, language=None)
    await wait_for_status(handle, "interviewing")
    await handle.execute_update(ApiDesignWorkflow.send_message, "/rooms")
    await env.sleep(timedelta(hours=25))
    state = await delivered(env, handle)
    assert state.code is None and FakeCodegenWorkflow.languages == []
    assert state.code_error == "No implementation language was chosen for this session."
    assert state.verification_status == 'skipped'

    # Retrying cannot choose a language, so it is refused instead of restarting
    # a run that would only fail the same way.
    first_run = (await delivery(env, handle).describe()).run_id
    with pytest.raises(sessions.SessionBusy, match="Fork it"):
        await service.retry_generation(handle.id, 'server')
    assert (await delivery(env, handle).describe()).run_id == first_run


async def test_idle_session_with_problems_fails(server, idle):
    idle.draft_endpoints = [endpoint("/rooms", "Room")]
    handle = await start(server)
    await wait_for_status(handle, "interviewing")
    await abandoned(handle)
    state = await handle.query(ApiDesignWorkflow.get_state)
    assert state.status == "failed" and idle.documents == []


async def test_fork_keeps_api_as_it_was_at_the_message(server, live, live_connected, repository_selection):
    live.draft_endpoints = [endpoint("/rooms")]
    source = await start(server, repository_selection)
    await wait_for_status(source, "interviewing")
    await source.execute_update(ApiDesignWorkflow.send_message, "/bookings")
    # draft, /bookings, Recorded.

    fork = server.client.get_workflow_handle(await service.fork_session(source.id, 0))
    # A fork checks out its own copy of the repository first.
    state = await wait_for_status(fork, "interviewing")
    assert [item["path"] for item in state.api["endpoints"]] == ["/rooms"]
    assert state.requirements_document == "# Requirements"
    assert state.forked_from == {"session_id": source.id, "message_index": 0}
    assert (await service.get_session(fork.id))["repository"] == repository_selection

    # Forking after a user message answers it again from the API it had then.
    regenerated = server.client.get_workflow_handle(await service.fork_session(source.id, 1))
    state = await wait_for_status(regenerated, "interviewing")
    assert len(state.messages) == 3
    assert [item["path"] for item in state.api["endpoints"]] == ["/rooms", "/bookings"]
    assert state.repository == repository_selection
    nested = server.client.get_workflow_handle(await service.fork_session(fork.id, 0))
    assert (await wait_for_status(nested, "interviewing")).repository == repository_selection
    await nested.terminate()
    for handle in (source, fork, regenerated):
        await handle.terminate()
