"""Requirements sessions: one long-running Temporal workflow per interview."""

import dataclasses
import logging
from typing import Any

from app.chat_requirements import branches as chat_branches
from app.config import TASK_QUEUE
from app.delivery import service as delivery_service
from app.delivery.models import DeliveryProgress, RetryStage
from app.github.models import RepositorySelection
from app.requirements import store as requirements_store
from app.requirements.lookup import requirements_session_lookup
from app.requirements.models import DIRECT_KINDS, RequirementsState
from app.requirements.prompt import opening_message, task_messages
from app.requirements_review.models import forked_review, review_id, review_view
from app.tasks.models import FORK_SUFFIX, TaskFlowState
from app.tasks.service import (
    derived_name, fork_name_source, new_ids, start_task_flow, task_queue_of,
)
from app.temporal.client import connect_temporal
from app.temporal.registry import register
from app.temporal.sessions import (
    FLOW_CLOSED, SessionBusy, flow_closed, fork_messages, start_update, state_at_message,
)

logger = logging.getLogger(__name__)


async def create_session(
    state: RequirementsState | None = None, *, repository: RepositorySelection | None = None,
    task: str = "", name: str = "", origin: str = "new", task_queue: str | None = None,
) -> dict[str, str | None]:
    """Start a new top-level task flow whose requirements stage interviews in `repository`
    from what needs to be done (`task`), without a kind of task, which the interviewer
    proposes and records once the user confirms it; or from a prepared `state` such as a
    fork. The task flow creates only this requirements stage at start, and its other
    stages when the session is finalized. Returns the session's and the task flow's IDs."""
    if state is None:
        if repository is None:
            raise ValueError("A requirements session needs a repository.")
        if not task.strip():
            raise ValueError("Say what needs to be done.")
        state = RequirementsState(messages=task_messages(task), repository=repository)
    ids = new_ids()
    session_id = ids["requirements_session_id"]
    state.task_flow_id = ids["task_flow_id"]
    state.next_session_id = ids["architecture_session_id"]
    # The task flow's requirements review of this session.
    state.review_id = review_id(session_id)
    client = await connect_temporal()
    task_flow_id = await start_task_flow(ids["task_flow_id"], TaskFlowState(
        kind=state.kind, repository=state.repository, task=task.strip(), name=name,
        origin=origin,  # type: ignore[arg-type]
        requirements_session_id=session_id,
        review_session_id=state.review_id,
        architecture_session_id=ids["architecture_session_id"],
        api_design_session_id=ids["api_design_session_id"],
        requirements=state,
    ), client, task_queue or TASK_QUEUE, session_id)
    await register(session_id)
    logger.info("Started requirements session %s in task flow %s", session_id,
                task_flow_id)
    return {"session_id": session_id,
            **({"task_flow_id": task_flow_id} if task_flow_id else {})}


async def start_session(
    state: RequirementsState | None = None, *, repository: RepositorySelection | None = None,
    task: str = "",
) -> str:
    """create_session, returning the session's ID alone."""
    created = await create_session(state, repository=repository, task=task)
    return created["session_id"]


async def fork_session(session_id: str, message_index: int) -> str:
    """fork, returning the new session's ID alone."""
    return (await fork(session_id, message_index))["session_id"]


async def fork(session_id: str, message_index: int) -> dict[str, str]:
    """A new session with the conversation up to the message, and the requirements as
    they were at that point, in a new top-level task flow of its own named after the
    original's; 409 once the session's flow has completed or been cancelled."""
    source = await get_state(session_id)
    if await flow_closed(source.task_flow_id or session_id):
        raise SessionBusy(FLOW_CLOSED)
    messages = fork_messages(source.messages, message_index)
    requirements = await state_at_message(
        session_id, source.messages, message_index,
        input_type=RequirementsState | None,
        default_input=RequirementsState(messages=[opening_message()]),
        activity="requirements_turn",
        key="requirements",
    )
    # The kind recorded at the fork point, None when the interviewer had recorded none.
    kind = await state_at_message(
        session_id, source.messages, message_index,
        input_type=RequirementsState | None,
        default_input=RequirementsState(messages=[opening_message()]),
        activity="requirements_turn",
        key="kind",
    )
    name = await derived_name(
        source.task_flow_id, fork_name_source(source.requirements, "Requirements"),
        FORK_SUFFIX, await connect_temporal())
    created = await create_session(RequirementsState(
        messages=messages,
        requirements=requirements,
        kind=kind,
        retired=source.retired,
        repository=source.repository,
        forked_from={"session_id": session_id, "message_index": message_index},
        # The review continues from the round the original had reached.
        review=forked_review(source.review, messages),
    ), name=name, origin="fork",
        task_queue=await task_queue_of(session_id, await connect_temporal()))
    # The fork's task flow gets the requirements the session had created at the fork point.
    await requirements_store.fork_flow(source.task_flow_id, created.get("task_flow_id"),
                                       source.repository, requirements or [],
                                       source.retired)
    # A fork of a session a chat branch started links to that chat as well.
    await chat_branches.record_fork(session_id, created["session_id"],
                                    created.get("task_flow_id"))
    logger.info("Forked requirements session %s after message %d as %s",
                session_id, message_index, created["session_id"])
    return created


async def send_message(session_id: str, message: str) -> None:
    await start_update(session_id, "send_message", message)
    logger.info("Sent message to requirements session %s", session_id)


async def answer_questions(session_id: str, answers: list[str]) -> None:
    await start_update(session_id, "answer_questions", answers)
    logger.info("Sent answers to requirements session %s", session_id)


async def answer_delivery_questions(session_id: str, workflow_id: str,
                                    answers: list[str]) -> None:
    if not _delivers(await get_state(session_id)):
        raise SessionBusy("This session's delivery asked no questions.")
    await delivery_service.answer(session_id, workflow_id, answers)


async def retry_message(session_id: str) -> None:
    await start_update(session_id, "retry_message")
    logger.info("Retrying message in requirements session %s", session_id)


async def finalize_session(session_id: str, force: bool = False) -> None:
    """Finalize the session; with `force` despite its requirements review."""
    await start_update(session_id, "finalize", force)
    logger.info("Finalizing requirements session %s%s", session_id,
                " with force" if force else "")


async def retry_review(session_id: str) -> None:
    await start_update(session_id, "retry_review")
    logger.info("Retrying the failed review round of requirements session %s", session_id)


async def update_checkout(session_id: str) -> None:
    await start_update(session_id, "update_checkout")
    logger.info("Updating the checkout of requirements session %s", session_id)


async def get_state(session_id: str) -> RequirementsState:
    client = await connect_temporal()
    handle = client.get_workflow_handle(session_id)
    return await handle.query("get_state", result_type=RequirementsState)


def _delivers(state: RequirementsState) -> bool:
    """Whether the session's own delivery builds its task, with no API design between."""
    return state.status == "completed" and state.kind in DIRECT_KINDS


async def retry_generation(session_id: str, stage: RetryStage) -> DeliveryProgress:
    if not _delivers(await get_state(session_id)):
        raise SessionBusy('Only failed generation can be retried.')
    return await delivery_service.retry(session_id, stage)


async def accept_findings(session_id: str, login: str) -> DeliveryProgress:
    if not _delivers(await get_state(session_id)):
        raise SessionBusy('The delivery has no open review findings.')
    return await delivery_service.accept_findings(session_id, login)


async def instruct_findings(session_id: str, instructions: str) -> DeliveryProgress:
    if not _delivers(await get_state(session_id)):
        raise SessionBusy('The delivery has no open review findings.')
    return await delivery_service.instruct_findings(session_id, instructions)


async def get_session(session_id: str) -> dict[str, Any]:
    state = await get_state(session_id)
    session = dataclasses.asdict(state)
    # Polled every few seconds; the page shows the task, not the repository's contract.
    # The API design is found through the architecture session.
    del session["contract"], session["api_design_session_id"], session["next_session_id"]
    del session["review_id"]
    session["review"] = review_view(state.review)
    delivery = None
    if _delivers(state):
        delivery = dataclasses.asdict(
            await delivery_service.get_progress(session_id)
            or DeliveryProgress(
                verification_status='waiting',
                baseline_status='waiting' if state.kind == 'bugfix' else 'not_applicable',
                routing_status='waiting' if state.kind == 'bugfix' else 'not_applicable'))
    return {"session_id": session_id, **session,
            "lookup_requirements": await requirements_session_lookup(session_id, state),
            "delivery": delivery,
            # The chat branch the session (or the one it was forked from) was started from.
            "source_chat": await chat_branches.source_chat(session_id)}
