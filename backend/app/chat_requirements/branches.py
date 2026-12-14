"""Whether a chat branch can start a requirements interview, and the links between a chat
branch and the requirements session it started."""

import logging
from typing import Any

from temporalio.client import WorkflowExecutionStatus
from temporalio.service import RPCError, RPCStatusCode

from app.chat_requirements import storage
from app.temporal.client import connect_temporal

logger = logging.getLogger(__name__)

# How long a claim of a start that has not finished holds the branch.
PENDING_SECONDS = 300


async def task_flow_cancelled(task_flow_id: str | None) -> bool:
    """Whether the task flow's latest run was cancelled, which releases its chat branch."""
    if not task_flow_id:
        return False
    client = await connect_temporal()
    try:
        description = await client.get_workflow_handle(task_flow_id).describe()
    except RPCError as exc:
        if exc.status != RPCStatusCode.NOT_FOUND:
            raise
        return False
    return description.status == WorkflowExecutionStatus.CANCELED


async def live_claim(chat_session_id: str) -> dict[str, Any] | None:
    """The session that holds the chat branch: one that is starting, or whose task flow
    was not cancelled. A claim found stale or cancelled is released."""
    row = await storage.origin(chat_session_id)
    if row is None:
        return None
    if row["pending"]:
        if storage.age_seconds(row["created_at"]) < PENDING_SECONDS:
            return row
        await storage.release(row["session_id"])
        return None
    if await task_flow_cancelled(row["task_flow_id"]):
        await storage.release(row["session_id"])
        return None
    return row


def _link(row: dict[str, Any]) -> dict[str, Any]:
    return {"session_id": row["session_id"], "task_flow_id": row["task_flow_id"]}


async def requirements_start(chat_session_id: str,
                             repository: Any | None) -> dict[str, Any]:
    """The chat branch's `requirements_start`."""
    if not repository:
        return {"available": False, "unavailable_reason": "no_repository", "session": None,
                "forks": []}
    row = await live_claim(chat_session_id)
    if row is None:
        return {"available": True, "unavailable_reason": None, "session": None, "forks": []}
    if row["pending"]:
        return {"available": False, "unavailable_reason": "session_started",
                "session": None, "forks": []}
    return {"available": False, "unavailable_reason": "session_started",
            "session": _link(row),
            "forks": [_link(item) for item in await storage.forks(row["claim_id"])]}


async def source_chat(session_id: str) -> dict[str, Any] | None:
    """The `source_chat` of a requirements session; None for one not started from a chat
    branch, or a fork of such a session."""
    try:
        row = await storage.of_session(session_id)
        if row is None or row["pending"]:
            return None
        request_id = await storage.head(row["chat_session_id"]) or row["request_id"]
    except Exception:  # noqa: BLE001 - the link is an aid; the session is still shown
        logger.warning("Could not read the chat of session %s", session_id, exc_info=True)
        return None
    return {"chat_session_id": row["chat_session_id"], "request_id": request_id,
            "via_fork": row["parent_session_id"] is not None}


async def record_fork(parent_session_id: str, session_id: str,
                      task_flow_id: str | None) -> None:
    """Link a fork of a requirements session to the chat branch that started it; never
    fails the fork."""
    try:
        await storage.add_fork(session_id, task_flow_id, parent_session_id)
    except Exception:  # noqa: BLE001 - the fork stands without the link
        logger.warning("Could not link the fork %s to its chat", session_id, exc_info=True)
