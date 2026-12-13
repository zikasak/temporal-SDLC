"""Starting a requirements interview from a chat branch: preparing its content with an LLM,
and starting the requirements session from the user's confirmed (edited) preview."""

import logging
import uuid
from datetime import timedelta
from typing import Any, cast

import psycopg

from app.chat_requirements import branches, storage
from app.config import TASK_QUEUE
from app.conversations.errors import ConversationNotReady, ConversationNotRetryable
from app.conversations.service import PREPARATION_PREFIX, get_llm_request
from app.github.errors import GitHubError
from app.github.service import resolve_repository_selection
from app.requirements import service as requirements_service
from app.requirements import store as requirements_store
from app.requirements.lookup import checkout_requirements
from app.requirements.models import CATEGORY_PREFIXES, RequirementsState
from app.requirements.prompt import task_messages
from app.temporal.client import connect_temporal
from app.temporal.registry import register
from app.temporal.sessions import SessionBusy

logger = logging.getLogger(__name__)

# The longest a preparation may run, with the time to queue and to check out.
PREPARATION_RUN_TIMEOUT = timedelta(minutes=50)


def _new_preparation_id() -> str:
    return f"{PREPARATION_PREFIX}{uuid.uuid4().hex}"


async def start_preparation(request_id: str) -> str:
    """Prepare a requirements interview from the chat branch whose latest ordinary request
    is `request_id`; the new preparation request's ID."""
    record = await get_llm_request(request_id)
    if record["request_type"] != "chat":
        raise ConversationNotReady("A requirements interview is prepared from a chat request.")
    session_id = record["session_id"]
    repository = record.get("repository")
    if not repository:
        raise ConversationNotReady(
            "This chat has no repository, so it cannot start a requirements interview.")
    latest = await storage.head(session_id)
    if latest is not None and latest != request_id:
        raise ConversationNotReady(
            "This is not the latest request of the chat branch; use its latest request.")
    if record["status"] == "running":
        raise ConversationNotReady("The chat branch's latest request is still running.")
    if await branches.live_claim(session_id) is not None:
        raise SessionBusy("This chat branch has started a requirements session already.")
    messages = record["messages"]
    if not messages:
        raise ConversationNotReady("The chat branch has no conversation to prepare from.")
    preparation_id = _new_preparation_id()
    client = await connect_temporal()
    handle = await client.start_workflow(
        "RequirementsPreparationWorkflow",
        args=[messages, session_id],
        id=preparation_id,
        task_queue=TASK_QUEUE,
        run_timeout=PREPARATION_RUN_TIMEOUT,
        memo={"messages": messages, "parent_request_id": request_id,
              "session_id": session_id, "repository": repository,
              "request_type": "requirements_preparation"},
    )
    await register(handle.id)
    logger.info("Started requirements preparation %s after request %s (session %s)",
                handle.id, request_id, session_id)
    return handle.id


async def retry_preparation(preparation_id: str) -> str:
    """Run a failed preparation again; the new preparation request's ID."""
    previous = await get_llm_request(preparation_id)
    if previous["status"] not in {"failed", "canceled", "terminated", "timed_out"}:
        raise ConversationNotRetryable("Only an unsuccessful request can be retried.")
    after = previous["parent_request_id"]
    if not after:
        raise ConversationNotRetryable("This request has no conversation to prepare from.")
    return await start_preparation(after)


def number_requirements(prepared: list[dict[str, Any]], taken: set[str],
                        ) -> list[dict[str, Any]]:
    """The prepared requirements as recorded ones: each numbered after the highest ID of
    its category among those `taken`."""
    highest: dict[str, int] = {}
    for item_id in taken:
        prefix, _, number = str(item_id).upper().partition("-")
        if number.isdigit():
            highest[prefix] = max(highest.get(prefix, 0), int(number))
    numbered = []
    for item in prepared:
        prefix = CATEGORY_PREFIXES[item["category"]]
        highest[prefix] = highest.get(prefix, 0) + 1
        numbered.append({
            "id": f"{prefix}-{highest[prefix]}", "category": item["category"],
            "title": item["title"], "description": item["description"],
            "priority": item["priority"],
        })
    return numbered


async def _taken_ids(chat_session_id: str, repository: dict[str, Any]) -> set[str]:
    """The IDs of the requirements the branch already has: those synced from it and those
    of the contract in the chat's checkout."""
    taken: set[str] = set()
    try:
        taken |= {str(item["id"]) for item in await requirements_store.baseline(
            repository["full_name"], repository["branch"])}
    except (OSError, psycopg.Error):
        logger.warning("The stored requirements of %s@%s could not be read",
                       repository["full_name"], repository["branch"], exc_info=True)
    taken |= {str(item.get("id")) for item in await checkout_requirements(chat_session_id)
              if isinstance(item, dict)}
    return taken


async def start_session(request_id: str, task: str, kind: str,
                        requirements: list[dict[str, Any]]) -> dict[str, str | None]:
    """Start a requirements session in the chat's repository and branch from the confirmed
    preview: a new top-level task flow with the task, the chosen kind recorded and the
    requirements recorded. Returns the session's and the task flow's IDs."""
    record = await get_llm_request(request_id)
    chat_session_id = record["session_id"]
    repository = record.get("repository")
    if not repository:
        raise ConversationNotReady(
            "This chat has no repository, so it cannot start a requirements interview.")
    try:
        selection = await resolve_repository_selection(
            repository["full_name"], repository["branch"])
    except GitHubError as exc:
        if exc.status_code in (404, 422):
            raise SessionBusy("The chat's repository or branch no longer exists.") from exc
        raise
    if await branches.live_claim(chat_session_id) is not None:
        raise SessionBusy("This chat branch has started a requirements session already.")
    latest = await storage.head(chat_session_id) or (
        record["parent_request_id"] if request_id.startswith(PREPARATION_PREFIX)
        and record["parent_request_id"] else request_id)
    token = await storage.claim(chat_session_id, latest)
    if token is None:
        raise SessionBusy("This chat branch has started a requirements session already.")
    try:
        numbered = number_requirements(
            requirements, await _taken_ids(chat_session_id, cast(dict[str, Any], repository)))
        state = RequirementsState(
            messages=task_messages(task), requirements=cast(Any, numbered),
            kind=cast(Any, kind), repository=selection)
        created = await requirements_service.create_session(state, task=task)
        task_flow_id = created.get("task_flow_id")
        await storage.complete(token, created["session_id"], task_flow_id)
    except BaseException:
        await storage.delete(token)
        raise
    if task_flow_id:
        # The lookups resolve the recorded requirements at once; the interview writes
        # them again with its first turn.
        try:
            await requirements_store.link_flow(task_flow_id, selection["full_name"],
                                               selection["branch"])
            await requirements_store.write_session(task_flow_id, numbered)
        except (OSError, psycopg.Error):
            logger.warning("The requirements of %s were not stored yet", task_flow_id,
                           exc_info=True)
    logger.info("Started requirements session %s from chat session %s",
                created["session_id"], chat_session_id)
    return created
