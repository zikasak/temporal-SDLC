"""Every workflow execution in the namespace, newest first, from Temporal visibility."""

import base64
import binascii
import logging
from datetime import datetime, timezone
from typing import Any

from temporalio.api.common.v1 import WorkflowExecution as ExecutionRef
from temporalio.api.workflowservice.v1 import DeleteWorkflowExecutionRequest
from temporalio.client import Client, WorkflowExecution
from temporalio.service import RPCError, RPCStatusCode

from app.db import connect
from app.delivery import acceptances
from app.delivery.acceptances import RECORD_TYPE as ACCEPTANCE_RECORD_TYPE
from app.delivery.models import FOLLOW_UP_PREFIX, delivery_id
from app.github.client import NAME_PATTERN as REPOSITORY_PATTERN
from app.temporal.client import connect_temporal
from app.temporal.execution_fields import (
    BRANCH_ATTRIBUTE,
    DELIVERY_SESSION_MEMO,
    FLOW_STATE_ATTRIBUTE,
    LINKED_ATTRIBUTE,
    LINKED_STAGES_MEMO,
    ONBOARDING_ATTRIBUTE,
    REPOSITORY_ATTRIBUTE,
    REPOSITORY_MEMO,
    STARTED_BY_MEMO,
    TASK_NAME_ATTRIBUTE,
    TASK_ORIGIN_ATTRIBUTE,
    UNRESOLVED_ATTRIBUTE,
    WAITING_ATTRIBUTE,
)
from app.temporal.search_attributes import ensure_search_attributes  # noqa: F401 - re-exported

logger = logging.getLogger(__name__)

WORKFLOW_TYPES = (
    "LLMRequestWorkflow",
    "TaskWorkflow",
    "RequirementsWorkflow",
    "RequirementsReviewWorkflow",
    "ArchitectureWorkflow",
    "ApiDesignWorkflow",
    "OnboardingWorkflow",
    "DeliveryWorkflow",
    "CodegenWorkflow",
)
# A preparation of a requirements interview from a chat branch: not a flow of its own.
PREPARATION_TYPE = "RequirementsPreparationWorkflow"
PAGE_SIZE = 50
# The values of the origin filter and field: what started a task flow.
ORIGINS = ("requirements", "onboarding")
# Task flows started before their origin was recorded were all started by a requirements
# interview, or a fork or fix round of one.
DEFAULT_ORIGIN = "requirements"
MAX_BRANCH_LENGTH = 255
MAX_WORKFLOW_ID_LENGTH = 1000
# The one-time removal of executions started before they recorded these fields.
UNTRACKED_MIGRATION = "delete-executions-without-repository-fields"
_MIGRATION_LOCK = 0x5EA2C4A7


class InvalidPageToken(ValueError):
    pass


class InvalidFilter(ValueError):
    pass


def _quote(value: str) -> str:
    """A string literal of a visibility query."""
    if "'" not in value:
        return f"'{value}'"
    if '"' not in value:
        return f'"{value}"'
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def check_filters(repository: str | None, branch: str | None,
                  origin: str | None = None, parent: str | None = None,
                  top_level: bool = False) -> None:
    """Raise InvalidFilter for a malformed filter value; None means no filter."""
    if parent is not None:
        if top_level:
            raise InvalidFilter("parent and top_level cannot be combined.")
        if (not parent.strip() or len(parent) > MAX_WORKFLOW_ID_LENGTH
                or any(ord(c) < 32 or ord(c) == 127 for c in parent)):
            raise InvalidFilter("parent is not a valid workflow ID.")
    if repository is not None and not REPOSITORY_PATTERN.fullmatch(repository):
        raise InvalidFilter("repository must be of the form owner/name.")
    if branch is not None:
        if not branch.strip():
            raise InvalidFilter("branch must not be empty.")
        if len(branch) > MAX_BRANCH_LENGTH or any(ord(c) < 32 or ord(c) == 127 for c in branch):
            raise InvalidFilter("branch is not a valid branch name.")
    if origin is not None and origin not in ORIGINS:
        raise InvalidFilter("origin must be requirements or onboarding.")


def _query(workflow_type: str | None, repository: str | None, branch: str | None,
           origin: str | None, parent: str | None = None,
           top_level: bool = False, linked: list[str] | None = None) -> str | None:
    # Records of acceptances of closed deliveries' findings are not flows.
    # Nor are the preparations of requirements interviews from a chat branch.
    clauses = [f"WorkflowType != '{ACCEPTANCE_RECORD_TYPE}'",
               f"WorkflowType != '{PREPARATION_TYPE}'"]
    # A session's delivery is its child, except for a run started again on its own after
    # the session closed: it is listed under the session by its ID, never at the top. A
    # flow that carries on a closed delivery, such as a fix a pull request comment asked
    # for after the pull request was merged, is a top-level flow of its own, as is the
    # task flow that holds the fix round of a closed task's delivery. Stages of a task are
    # children of its task flow, so never top-level.
    if top_level:
        clauses.append("ParentWorkflowId IS NULL AND (WorkflowType != 'DeliveryWorkflow' "
                       f"OR WorkflowId STARTS_WITH '{delivery_id(FOLLOW_UP_PREFIX)}')")
    if parent is not None:
        # The direct children, executions started on their own but listed under the flow
        # (a task's delivery started again after its task flow closed), the earlier stages
        # of another task a forked or fix-round task flow links to and, for a session from
        # before task flows, its delivery started again on its own. A stage's own
        # delivery-like ID never lists another stage of its task: that has a parent.
        alternatives = [f"ParentWorkflowId = {_quote(parent)}",
                        f"{LINKED_ATTRIBUTE.name} = {_quote(parent)}",
                        f"(WorkflowId = {_quote(delivery_id(parent))} "
                        f"AND ParentWorkflowId IS NULL AND {LINKED_ATTRIBUTE.name} IS NULL)"]
        if linked:
            alternatives.append(
                "WorkflowId IN (" + ", ".join(_quote(item) for item in linked) + ")")
        clauses.append("(" + " OR ".join(alternatives) + ")")
    # workflow_type is checked against WORKFLOW_TYPES, so it is safe to inline.
    if workflow_type:
        clauses.append(f"WorkflowType = '{workflow_type}'")
    if repository is not None:
        clauses.append(f"{REPOSITORY_ATTRIBUTE.name} = {_quote(repository.lower())}")
    if branch is not None:
        clauses.append(f"{BRANCH_ATTRIBUTE.name} = {_quote(branch)}")
    if origin is not None:
        # Only task flows have an origin; those from before it was recorded count as
        # started by a requirements interview.
        clauses.append("WorkflowType = 'TaskWorkflow'")
        if origin == DEFAULT_ORIGIN:
            clauses.append(f"({TASK_ORIGIN_ATTRIBUTE.name} = {_quote(origin)} "
                           f"OR {TASK_ORIGIN_ATTRIBUTE.name} IS NULL)")
        else:
            clauses.append(f"{TASK_ORIGIN_ATTRIBUTE.name} = {_quote(origin)}")
    return " AND ".join(clauses) or None


async def _repository(item: WorkflowExecution) -> dict[str, Any] | None:
    try:
        selection = await item.memo_value(REPOSITORY_MEMO, None)
    except Exception:  # noqa: BLE001 - an unreadable memo lists as no repository
        logger.warning("Unreadable repository of execution %s", item.id, exc_info=True)
        return None
    if not isinstance(selection, dict) or not selection.get("full_name"):
        return None
    return {
        "provider": selection.get("provider", "github"),
        "repository_id": selection.get("repository_id"),
        "full_name": selection["full_name"],
        "html_url": selection.get("html_url"),
        "private": selection.get("private"),
        "branch": selection.get("branch"),
    }


# Executions that can wait for the user, and those that have a delivery.
WAITING_TYPES = ("TaskWorkflow", "RequirementsWorkflow", "RequirementsReviewWorkflow",
                 "ArchitectureWorkflow", "ApiDesignWorkflow", "OnboardingWorkflow",
                 "DeliveryWorkflow")
FINDINGS_TYPES = ("TaskWorkflow", "OnboardingWorkflow", "DeliveryWorkflow")
OPEN_STATUSES = ("running", "continued_as_new")


async def _memo(item: WorkflowExecution, key: str) -> Any:
    try:
        return await item.memo_value(key, None)
    except Exception:  # noqa: BLE001 - an unreadable memo counts as none
        logger.warning("Unreadable memo %s of execution %s", key, item.id, exc_info=True)
        return None


async def _linked_stages(client: Client, parent: str) -> list[str]:
    """The earlier stages of another task that the task flow `parent` links to."""
    try:
        description = await client.get_workflow_handle(parent).describe()
    except RPCError as exc:
        if exc.status != RPCStatusCode.NOT_FOUND:
            raise
        return []
    if description.workflow_type != "TaskWorkflow":
        return []
    linked = await _memo(description, LINKED_STAGES_MEMO)
    return [str(item) for item in linked or [] if isinstance(item, str) and item][:100]


async def _findings_accepted(client: Client, item: WorkflowExecution) -> bool:
    """Whether the open findings of the closed flow's delivery were accepted after it
    closed, which the closed workflow could not record itself."""
    if item.workflow_type == "DeliveryWorkflow":
        session_id = item.id.removeprefix("delivery-")
        run_id = item.run_id
    else:
        session_id = await _memo(item, DELIVERY_SESSION_MEMO)
        if item.workflow_type == "OnboardingWorkflow":
            session_id = item.id
        if not isinstance(session_id, str) or not session_id:
            return False
        try:
            description = await client.get_workflow_handle(delivery_id(session_id)).describe()
        except RPCError as exc:
            if exc.status != RPCStatusCode.NOT_FOUND:
                raise
            return False
        run_id = description.run_id
    if not run_id:
        return False
    return await acceptances.find(client, session_id, run_id) is not None


def may_delete(user: dict[str, Any] | None, starter: Any) -> bool:
    """Whether `user` may delete a task flow its starter (the memo's user ID, or None
    when it has none) started: the administrator always, otherwise only the starter."""
    if not user:
        return False
    if user.get("admin") is True:
        return True
    return isinstance(starter, int) and not isinstance(starter, bool) and starter == user.get("id")


async def _execution(item: WorkflowExecution, client: Client | None = None,
                     linked: frozenset[str] = frozenset(),
                     user: dict[str, Any] | None = None) -> dict[str, Any]:
    attributes = item.typed_search_attributes
    repository = await _repository(item)
    branch = repository["branch"] if repository else None
    status = item.status.name.lower() if item.status else "unknown"
    flow_state = attributes.get(FLOW_STATE_ATTRIBUTE)
    if flow_state in ("pending", "skipped", "completed"):
        # A stage created before the stages it depends on finished, one that never ran,
        # or one that handed the task on and stays open until its task flow closes.
        status = flow_state
    closed = status not in OPEN_STATUSES and status != "pending"
    waiting = attributes.get(WAITING_ATTRIBUTE)
    if waiting is not None and closed:
        waiting = False
    if waiting is None and item.workflow_type in WAITING_TYPES and status in ("pending",
                                                                            "skipped"):
        waiting = False
    unresolved = attributes.get(UNRESOLVED_ATTRIBUTE)
    if unresolved and closed and client is not None and item.workflow_type in FINDINGS_TYPES:
        try:
            if await _findings_accepted(client, item):
                unresolved = False
        except Exception:  # noqa: BLE001 - the marker stays when the record is unreadable
            logger.warning("Acceptance of findings of %s not read", item.id, exc_info=True)
    return {
        "workflow_id": item.id,
        "run_id": item.run_id,
        "workflow_type": item.workflow_type,
        "status": status,
        "task_queue": item.task_queue,
        "parent_workflow_id": item.parent_id,
        "start_time": item.start_time.isoformat(),
        "close_time": item.close_time.isoformat() if item.close_time else None,
        "repository": repository,
        "branch": branch or (attributes.get(BRANCH_ATTRIBUTE) if repository else None),
        "name": (attributes.get(TASK_NAME_ATTRIBUTE)
                 if item.workflow_type == "TaskWorkflow" else None),
        "origin": ((attributes.get(TASK_ORIGIN_ATTRIBUTE) or DEFAULT_ORIGIN)
                   if item.workflow_type == "TaskWorkflow" else None),
        "linked": item.id in linked,
        "waiting_for_user": waiting if item.workflow_type in WAITING_TYPES else None,
        "unresolved_findings": unresolved if item.workflow_type in FINDINGS_TYPES else None,
        "deletable": (may_delete(user, await _memo(item, STARTED_BY_MEMO))
                      if item.workflow_type == "TaskWorkflow" else None),
    }


async def list_executions(
    workflow_type: str | None = None, page_token: str | None = None, *,
    repository: str | None = None, branch: str | None = None,
    origin: str | None = None, parent: str | None = None, top_level: bool = False,
    user: dict[str, Any] | None = None,
) -> dict[str, Any]:
    check_filters(repository, branch, origin, parent, top_level)
    try:
        token = base64.b64decode(page_token, altchars=b"-_", validate=True) if page_token else None
    except (binascii.Error, ValueError) as exc:
        raise InvalidPageToken("Invalid page token.") from exc
    client = await connect_temporal()
    linked = await _linked_stages(client, parent) if parent is not None else []
    query = _query(workflow_type, repository, branch, origin, parent, top_level, linked)
    executions = client.list_workflows(query, page_size=PAGE_SIZE, next_page_token=token)
    await executions.fetch_next_page()
    next_token = executions.next_page_token
    linked_ids = frozenset(linked)
    return {
        "workflows": [await _execution(item, client, linked_ids, user)
                      for item in executions.current_page or []],
        "next_page_token": base64.urlsafe_b64encode(next_token).decode() if next_token else None,
    }


async def delete_untracked_executions(client: Client) -> None:
    """Once per instance: delete the executions started before executions recorded their
    repository, branch and onboarding ID, so that every listed execution carries them."""
    async with await connect() as conn:
        await conn.execute("CREATE SCHEMA IF NOT EXISTS app")
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS app.temporal_migrations (
                name text PRIMARY KEY,
                done_at timestamptz NOT NULL DEFAULT now()
            )
        """)
        await conn.commit()
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(%s)", (_MIGRATION_LOCK,))
            cursor = await conn.execute(
                "SELECT 1 FROM app.temporal_migrations WHERE name = %s", (UNTRACKED_MIGRATION,))
            if await cursor.fetchone() is not None:
                return
            cutoff = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            query = (f"StartTime < '{cutoff}' AND {REPOSITORY_ATTRIBUTE.name} IS NULL "
                     f"AND {ONBOARDING_ATTRIBUTE.name} IS NULL")
            deleted = 0
            async for item in client.list_workflows(query):
                await client.workflow_service.delete_workflow_execution(
                    DeleteWorkflowExecutionRequest(
                        namespace=client.namespace,
                        workflow_execution=ExecutionRef(workflow_id=item.id,
                                                        run_id=item.run_id)))
                deleted += 1
            await conn.execute(
                "INSERT INTO app.temporal_migrations (name) VALUES (%s)", (UNTRACKED_MIGRATION,))
            logger.info("Deleted %d executions without recorded repository fields", deleted)


async def prepare_namespace(client: Client) -> None:
    """Search attributes first, then the one-time cleanup; a failed cleanup is tried again
    at the next start and does not keep the worker from running."""
    await ensure_search_attributes(client)
    try:
        await delete_untracked_executions(client)
    except Exception:  # noqa: BLE001 - retried at the next start
        logger.exception("Could not delete executions without recorded repository fields")
