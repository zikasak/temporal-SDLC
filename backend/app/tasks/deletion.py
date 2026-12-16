"""Deleting a task flow for good: its pull request, executions, documents, requirements
layer and records. Each step can be repeated, so that a deletion that failed part-way is
finished by asking again."""

import logging
from dataclasses import dataclass, field
from typing import Any, Awaitable

import psycopg
from fastapi import HTTPException
from temporalio.api.common.v1 import WorkflowExecution as ExecutionRef
from temporalio.api.workflowservice.v1 import DeleteWorkflowExecutionRequest
from temporalio.client import Client, WorkflowExecution, WorkflowExecutionStatus
from temporalio.service import RPCError, RPCStatusCode

from app.chat_requirements import storage as chat_storage
from app.delivery import mentions as delivery_mentions
from app.delivery.acceptances import RECORD_TYPE as ACCEPTANCE_RECORD_TYPE
from app.delivery.models import delivery_id
from app.documents.generated import delete_session_documents
from app.github import client as github_client
from app.github import service as github_service
from app.github import storage as github_storage
from app.onboarding import storage as onboarding_storage
from app.requirements import store as requirements_store
from app.requirements_review.models import review_id
from app.tasks.models import TASK_FLOW_TYPE
from app.tasks.service import task_flow_state
from app.temporal import registry
from app.temporal.client import TemporalUnavailable, connect_temporal
from app.temporal.execution_fields import (
    DELIVERY_SESSION_MEMO, LINKED_ATTRIBUTE, LINKED_STAGES_MEMO, REPOSITORY_MEMO,
    STARTED_BY_MEMO,
)
from app.temporal.executions import _memo, _quote, may_delete

logger = logging.getLogger(__name__)

TERMINATION = "The task flow was deleted."
# The longest chain of stages below a task flow (a delivery's code generation is the
# deepest) the search for its descendants follows.
MAX_DEPTH = 6
BATCH = 50


class DeletionFailed(Exception):
    """A step of the deletion failed; the flow stays listed and a repeat finishes it."""

    def __init__(self, step: str, detail: str, status: int) -> None:
        super().__init__(detail)
        self.step = step
        self.detail = detail
        self.status = status


@dataclass
class Family:
    """The executions of a task flow: every run of each stage below it, and the IDs the
    stages' sessions are known by."""

    descendants: list[WorkflowExecution] = field(default_factory=list)
    # The IDs of the stages' sessions, which documents and records are kept under.
    sessions: set[str] = field(default_factory=set)
    # The sessions the deliveries are named after.
    deliveries: set[str] = field(default_factory=set)
    # Every stage's workflow ID, as a forked task flow links to it.
    stage_ids: set[str] = field(default_factory=set)


def _unreachable(exc: BaseException) -> str | None:
    """What could not be reached, when that is what failed."""
    if isinstance(exc, (TemporalUnavailable, TimeoutError)):
        return "Temporal could not be reached."
    if isinstance(exc, RPCError) and exc.status in (
            RPCStatusCode.UNAVAILABLE, RPCStatusCode.DEADLINE_EXCEEDED):
        return "Temporal could not be reached."
    if isinstance(exc, (psycopg.OperationalError, OSError)):
        return "The storage could not be reached."
    return None


async def _step(name: str, action: Awaitable[Any]) -> Any:
    try:
        return await action
    except DeletionFailed:
        raise
    except Exception as exc:  # noqa: BLE001 - reported with the step that failed
        logger.exception("Deleting a task flow failed at %s", name)
        unreachable = _unreachable(exc)
        if unreachable:
            raise DeletionFailed(name, unreachable, 503) from exc
        raise DeletionFailed(name, f"The deletion failed at the step {name}.", 500) from exc


async def _list(client: Client, query: str) -> list[WorkflowExecution]:
    return [item async for item in client.list_workflows(query)]


async def _by_ids(client: Client, ids: list[str]) -> list[WorkflowExecution]:
    found: list[WorkflowExecution] = []
    for start in range(0, len(ids), BATCH):
        batch = ids[start:start + BATCH]
        found.extend(await _list(
            client, "WorkflowId IN (" + ", ".join(_quote(item) for item in batch) + ")"))
    return found


async def _find_family(client: Client, task_flow_id: str, state: Any,
                       flow: list[WorkflowExecution]) -> Family:
    """Every run of every stage below the task flow: its children and theirs, the
    deliveries started again on their own after it closed, and the stages its state
    names."""
    explicit: set[str] = set()
    # Stages of another task flow that this one (a fork or fix round) only links to: they
    # belong to that flow and survive this deletion.
    linked: set[str] = set()
    if state is not None:
        for item in state.linked:
            if item:
                linked.add(item)
                linked.add(review_id(item))
                if item.startswith("delivery-"):
                    linked.add(item.removeprefix("delivery-"))
        for session in (state.onboarding_session_id, state.requirements_session_id,
                        state.review_session_id, state.architecture_session_id,
                        state.api_design_session_id, state.delivery_session_id):
            if session:
                explicit.add(session)
        explicit.update(item for item in state.created.values() if item)
        if state.delivery_session_id:
            explicit.add(delivery_id(state.delivery_session_id))
    for run in flow:
        session = await _memo(run, DELIVERY_SESSION_MEMO)
        if isinstance(session, str) and session:
            explicit.add(delivery_id(session))
    explicit -= linked
    own_delivery = state.delivery_session_id if state is not None else None
    found = await _list(client, f"{LINKED_ATTRIBUTE.name} = {_quote(task_flow_id)}")
    found.extend(await _by_ids(client, sorted(explicit)))
    family = Family()
    runs: set[tuple[str, str]] = set()
    seen = {task_flow_id}
    pending = [task_flow_id]
    for _ in range(MAX_DEPTH):
        for parent in pending:
            found.extend(await _list(client, f"ParentWorkflowId = {_quote(parent)}"))
        pending = []
        for item in found:
            if item.id == task_flow_id or item.id in linked:
                continue
            if (item.id, item.run_id) not in runs:
                runs.add((item.id, item.run_id))
                family.descendants.append(item)
            if item.id not in seen:
                seen.add(item.id)
                pending.append(item.id)
        found = []
        if not pending:
            break
    for item in family.descendants:
        family.stage_ids.add(item.id)
        family.sessions.add(item.id)
    for workflow_id in {*family.stage_ids, *explicit}:
        if workflow_id.startswith("delivery-"):
            family.deliveries.add(workflow_id.removeprefix("delivery-"))
    if own_delivery:
        family.deliveries.add(own_delivery)
    family.deliveries -= linked
    family.stage_ids.update(explicit)
    family.sessions.update(explicit)
    family.sessions.update(family.deliveries)
    return family


def _pull_request_link(row: dict[str, Any]) -> str:
    return f"https://github.com/{row['repository']}/pull/{row['number']}"


async def _close_pull_request(sessions: set[str]) -> dict[str, Any]:
    """Close the delivery's open pull request, leaving its branch. A pull request that
    cannot be closed is reported as left open, never as a failure."""
    rows = await github_storage.pull_requests_of(sorted(sessions))
    closed: str | None = None
    left_open: str | None = None
    for row in rows:
        link = _pull_request_link(row)
        try:
            token = await github_service.installation_token(
                await github_storage.get_connection())
            current = await github_client.get_pull_request_state(
                token, row["repository"], row["number"])
            if current is None or current["state"] != "open":
                continue
            await github_client.close_pull_request(token, row["repository"], row["number"])
            closed = link
        except Exception as exc:  # noqa: BLE001 - never fails the deletion
            logger.warning("Pull request %s not closed: %s", link, exc)
            left_open = link
    if left_open:
        return {"pull_request_status": "left_open", "pull_request_url": left_open}
    if closed:
        return {"pull_request_status": "closed", "pull_request_url": closed}
    return {"pull_request_status": "none", "pull_request_url": None}


def _running(item: WorkflowExecution) -> bool:
    return item.status in (None, WorkflowExecutionStatus.RUNNING)


async def _terminate(client: Client, workflow_id: str, run_id: str | None) -> None:
    try:
        await client.get_workflow_handle(workflow_id, run_id=run_id).terminate(
            reason=TERMINATION)
    except RPCError as exc:
        # Already closed, or already gone.
        if exc.status not in (RPCStatusCode.NOT_FOUND, RPCStatusCode.FAILED_PRECONDITION):
            raise


async def _stop(client: Client, flow: list[WorkflowExecution], family: Family) -> None:
    """Terminate the task flow and every open stage below it, without their cleanup."""
    for item in [*flow, *family.descendants]:
        if _running(item):
            await _terminate(client, item.id, item.run_id)


async def _notify_linked(client: Client, task_flow_id: str, family: Family,
                         repository: Any) -> None:
    """Tell the open task flows (forks and fix rounds) that link to the stages that they
    are gone."""
    gone = family.stage_ids | family.sessions
    query = "WorkflowType = 'TaskWorkflow' AND ExecutionStatus = 'Running'"
    full_name = repository.get("full_name") if isinstance(repository, dict) else None
    if full_name:
        query += f" AND Repository = {_quote(str(full_name).lower())}"
    for item in await _list(client, query):
        if item.id == task_flow_id:
            continue
        linked = await _memo(item, LINKED_STAGES_MEMO)
        mine = [entry for entry in linked or [] if isinstance(entry, str) and entry in gone]
        if not mine:
            continue
        try:
            await client.get_workflow_handle(item.id, run_id=item.run_id).signal(
                "unlink_stages", mine)
        except RPCError as exc:
            if exc.status not in (RPCStatusCode.NOT_FOUND, RPCStatusCode.FAILED_PRECONDITION):
                raise


async def _delete_execution(client: Client, item: WorkflowExecution) -> None:
    request = DeleteWorkflowExecutionRequest(
        namespace=client.namespace,
        workflow_execution=ExecutionRef(workflow_id=item.id, run_id=item.run_id or ""))
    for attempt in range(2):
        try:
            await client.workflow_service.delete_workflow_execution(request)
            return
        except RPCError as exc:
            if exc.status == RPCStatusCode.NOT_FOUND:
                return
            if exc.status != RPCStatusCode.FAILED_PRECONDITION or attempt:
                raise
            # Still open: visibility had not caught up with its termination.
            await _terminate(client, item.id, item.run_id)


async def _delete_executions(client: Client, task_flow_id: str,
                             family: Family) -> None:
    """Delete the stages' executions, the records of acceptances of their open findings,
    and the task flow's own, which goes last so that the flow stays listed until
    everything else is gone."""
    records: list[WorkflowExecution] = []
    for session in sorted(family.deliveries):
        records.extend(await _list(
            client, f"WorkflowType = '{ACCEPTANCE_RECORD_TYPE}' AND WorkflowId STARTS_WITH "
                    f"{_quote(f'findings-acceptance-{session}-')}"))
    for item in [*family.descendants, *records]:
        await _delete_execution(client, item)
    for item in await _list(client, f"WorkflowId = {_quote(task_flow_id)}"):
        await _delete_execution(client, item)


async def _delete_records(task_flow_id: str, family: Family) -> None:
    sessions = sorted(family.sessions)
    await github_storage.forget_pull_requests(sessions)
    await delivery_mentions.delete_sessions(sessions)
    await chat_storage.delete_flow(sessions, task_flow_id)
    await onboarding_storage.forget(sessions)
    await registry.forget(sorted({*family.stage_ids, *family.sessions, task_flow_id}))


async def delete_task_flow(task_flow_id: str, user: dict[str, Any]) -> dict[str, Any]:
    """Delete the task flow `task_flow_id` for `user`. HTTPException 404 for no such task
    flow, 403 for a user who may not delete it; DeletionFailed when a step failed."""
    client = await connect_temporal()
    try:
        description = await client.get_workflow_handle(task_flow_id).describe()
    except RPCError as exc:
        if exc.status != RPCStatusCode.NOT_FOUND:
            raise
        raise HTTPException(404, "Task flow not found") from None
    if description.workflow_type != TASK_FLOW_TYPE:
        raise HTTPException(404, "Task flow not found")
    if not may_delete(user, await _memo(description, STARTED_BY_MEMO)):
        raise HTTPException(
            403, "Only the user who started this task flow or the administrator can "
                 "delete it.")
    repository = await _memo(description, REPOSITORY_MEMO)

    async def discover() -> tuple[list[WorkflowExecution], Family, dict[str, Any]]:
        try:
            state = await task_flow_state(task_flow_id, client)
        except Exception:  # noqa: BLE001 - the stages found in Temporal are enough
            state = None
        flow = await _list(client, f"WorkflowId = {_quote(task_flow_id)}")
        family = await _find_family(client, task_flow_id, state, flow)
        # The pull request is closed first, while the delivery's records still exist.
        return flow, family, await _close_pull_request(family.sessions)

    flow, family, outcome = await _step("stop_executions", discover())
    await _step("stop_executions", _stop(client, flow, family))
    await _step("notify_linked_flows",
                _notify_linked(client, task_flow_id, family, repository))
    await _step("delete_documents", delete_session_documents(sorted(family.sessions)))
    await _step("delete_requirements", requirements_store.delete_flows([task_flow_id]))
    await _step("delete_records", _delete_records(task_flow_id, family))
    await _step("delete_executions", _delete_executions(client, task_flow_id, family))
    logger.info("Deleted task flow %s (pull request: %s)", task_flow_id,
                outcome["pull_request_status"])
    return {"task_flow_id": task_flow_id, **outcome}
