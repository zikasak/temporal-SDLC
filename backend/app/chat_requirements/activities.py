"""The LLM prepares a requirements interview from a chat branch, with the model settings of
the requirements interviewer."""

import re
import time
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage
from temporalio import activity
from temporalio.exceptions import ApplicationError

from app.chat_requirements import prepare
from app.documents import DocumentNotFound, read_document_text
from app.llm.graph import final_reply, get_message_graph, native_session
from app.llm.limits import AGENT_RECURSION_LIMIT
from app.llm.model import get_model, one_shot
from app.temporal.deadline import model_request_pacer
from app.temporal.tracing import trace_activity
from app.tracing import langchain_config

READ_PAGE_CHARS = 50000
SAFE_ERROR = "RequirementsPreparationError"


def _attached_ids(messages: list[dict[str, Any]]) -> list[str]:
    """The IDs of the documents attached in the messages, oldest first."""
    ids: list[str] = []
    for item in messages:
        attachment = item.get("attachment")
        document_id = attachment.get("document_id") if isinstance(attachment, dict) else None
        if (isinstance(document_id, str) and re.fullmatch(r"[0-9a-f]{32}", document_id)
                and document_id not in ids):
            ids.append(document_id)
    return ids


async def _document_text(document_id: str) -> str | None:
    """The parsed text of an attached document, up to the bound the preparation reads."""
    text = ""
    offset = 0
    while offset < prepare.DOCUMENT_READ_CHARS:
        try:
            page, total = await read_document_text(document_id, offset, READ_PAGE_CHARS)
        except DocumentNotFound:
            return text or None
        text += page
        offset += READ_PAGE_CHARS
        if offset >= total:
            break
    return text


@activity.defn
@trace_activity("prepare-requirements", feature="chat", as_type="agent")
async def prepare_requirements(messages: list[dict[str, Any]],
                               session_id: str | None = None) -> dict[str, Any]:
    """The task description, kind and requirements prepared from the chat branch's
    `messages` and the text of the documents attached in them."""
    documents: dict[str, str] = {}
    for document_id in _attached_ids(messages):
        text = await _document_text(document_id)
        if text:
            documents[document_id] = text
    started = time.perf_counter()
    try:
        model = one_shot(await get_model("requirements"))
        pacer = model_request_pacer()

        async def ask(prompt: str, system: str | None = None, run_name: str = "summarise") -> str:
            graph = get_message_graph([], model=model, after_model_request=pacer)
            prompt_messages = [HumanMessage(content=prompt)]
            if system:
                prompt_messages.insert(0, SystemMessage(content=system))
            async with native_session(model):
                result = await graph.ainvoke(
                    {"messages": prompt_messages},
                    config=langchain_config(recursion_limit=AGENT_RECURSION_LIMIT,
                                            run_name=run_name))
            return final_reply(result["messages"])

        body = await prepare.prepare_text(messages, documents, ask)
        answer = await ask(body, prepare.PREPARE_PROMPT, "prepare-requirements")
        prepared = prepare.parse_prepared(answer)
    except prepare.PreparationError as exc:
        activity.logger.warning("Requirements preparation for %s failed: %s", session_id, exc)
        raise ApplicationError(str(exc), type=SAFE_ERROR, non_retryable=True) from exc
    except ValueError as exc:
        # The provider's own message may carry credentials; it is only logged.
        activity.logger.warning("Requirements preparation for %s failed: %s", session_id,
                                type(exc).__name__)
        raise ApplicationError("The LLM is not configured or rejected the request.",
                               type=SAFE_ERROR, non_retryable=True) from None
    except Exception as exc:
        activity.logger.warning("Requirements preparation for %s failed: %s", session_id,
                                type(exc).__name__)
        raise ApplicationError("The LLM could not be reached or failed to answer.",
                               type=SAFE_ERROR, non_retryable=True) from None
    activity.logger.info("Prepared %d requirements for session %s in %.1fs",
                         len(prepared["requirements"]), session_id,
                         time.perf_counter() - started)
    return prepared
