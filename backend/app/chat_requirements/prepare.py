"""Preparing a requirements interview from a chat branch: the task description, the
proposed kind of task and the requirements, written by an LLM from the branch's messages
and the documents attached in it."""

import json
import re
from collections.abc import Awaitable, Callable
from typing import Any

from app.llm.questions import message_text

KINDS = ("new_service", "api_change", "bugfix", "maintenance", "docs")
CATEGORIES = ("functional", "non_functional", "technical")
PRIORITIES = ("must", "should", "could")
TASK_CHARS = 10000
TITLE_CHARS = 300
DESCRIPTION_CHARS = 10000
MAX_REQUIREMENTS = 200

# What fits the model at once; more is summarised in chunks first.
CONTEXT_CHARS = 60000
CHUNK_CHARS = 20000
# What of a document or the conversation is read at most.
DOCUMENT_READ_CHARS = 400000
CONVERSATION_READ_CHARS = 400000
# The latest part of a long conversation that is kept as written.
VERBATIM_CHARS = 30000
SUMMARY_CHARS = 2000

SUMMARY_PROMPT = f"""You summarise a part of a document or of a conversation for someone who will
write the requirements of a software task from it. Keep every concrete need, rule, number,
name, constraint, decision and open question; leave out greetings and repetition. Write at
most {SUMMARY_CHARS} characters of plain text and nothing else."""

PREPARE_PROMPT = f"""You prepare a requirements interview from a conversation between a user and an
assistant about a software repository. Read the conversation (and the documents attached to
it) and write what the user wants done.

Reply with one JSON object and nothing else, with these keys:
- "task": what needs to be done, as a clear description of the task in the user's terms, at
  most {TASK_CHARS} characters;
- "kind": the kind of task, one of
  "new_service" (a new service built from nothing),
  "api_change" (a change to an existing service's API, such as a new endpoint or a changed
  field),
  "bugfix" (a bugfix or another change to an existing service's behaviour that leaves its API
  as it is),
  "maintenance" (a change that leaves the API and behaviour as they are, such as to tests, a
  refactoring, CI, build or dependencies),
  "docs" (a change to documentation only);
- "requirements": a list of the requirements the conversation states or implies, each an
  object with "title" (a short name, at most {TITLE_CHARS} characters), "description" (one
  clear, testable statement), "category" (one of "functional", "non_functional",
  "technical") and "priority" (one of "must", "should", "could": "must" for anything
  mandatory, "could" for nice-to-haves, otherwise "should"). Write at most {MAX_REQUIREMENTS}
  of them. Record only what the conversation says or clearly implies; do not invent needs.
  State each requirement about what the system does as behaviour a test sees from outside:
  through its HTTP API, a page of its user interface, a function or class of its code that a
  test calls, or a surface the repository declares for tests (such as a command-line tool).
  Never state it as what a script, Dockerfile, CI configuration or the inside of a container
  must contain or do: when the problem lies in such a file, state the behaviour of the code
  or the API that uses its result. When the conversation proposes a fix, such as a code
  review finding's required correction, record the behaviour the fix has to achieve, not
  where or how to make it.

Write in the language of the conversation. Never reveal credentials or secrets."""


class PreparationError(ValueError):
    """The model's answer cannot be used; the message is safe to show."""


def _chunks(text: str, size: int = CHUNK_CHARS) -> list[str]:
    return [text[start:start + size] for start in range(0, len(text), size)]


def transcript(messages: list[dict[str, Any]], documents: dict[str, str]) -> str:
    """The conversation as text; `documents` are the texts of the attached ones by ID."""
    parts = []
    for item in messages:
        who = "User" if item.get("role") == "user" else "Assistant"
        text = message_text(item)
        attachment = item.get("attachment")
        if isinstance(attachment, dict):
            document_id = str(attachment.get("document_id") or "")
            text += f"\n[Attached document: {attachment.get('filename', 'document')}]"
            if document_id in documents:
                text += f"\n<document>\n{documents[document_id]}\n</document>"
        parts.append(f"{who}: {text}")
    return "\n\n".join(parts)


Ask = Callable[[str], Awaitable[str]]


async def condensed(text: str, ask: Ask, *, keep_tail: int = 0, limit: int = CONTEXT_CHARS,
                    label: str = "text") -> str:
    """`text` as it fits the model: unchanged when it does, else its beginning summarised
    chunk by chunk, with the last `keep_tail` characters as written."""
    if len(text) <= limit:
        return text
    head, tail = (text[:-keep_tail], text[-keep_tail:]) if keep_tail else (text, "")
    summaries = []
    for index, chunk in enumerate(_chunks(head), start=1):
        summary = await ask(f"{SUMMARY_PROMPT}\n\nPart {index} of the {label}:\n{chunk}")
        summaries.append(summary.strip()[:SUMMARY_CHARS])
    joined = f"[Summary of the earlier {label}]\n" + "\n\n".join(summaries)
    if tail:
        joined += f"\n\n[The rest of the {label}, as written]\n{tail}"
    # A very long text summarised is still too long: summarise the summaries once more.
    if len(joined) > limit and len(summaries) > 1:
        return await condensed(joined, ask, keep_tail=0, limit=limit, label=label)
    return joined[:limit * 2]


async def prepare_text(messages: list[dict[str, Any]], documents: dict[str, str],
                       ask: Ask) -> str:
    """The user message of the preparation: the conversation, long documents and long
    conversations summarised first."""
    shortened: dict[str, str] = {}
    for document_id, text in documents.items():
        shortened[document_id] = await condensed(
            text[:DOCUMENT_READ_CHARS], ask, limit=CHUNK_CHARS, label="document")
    conversation = transcript(messages, shortened)
    conversation = await condensed(
        conversation[-CONVERSATION_READ_CHARS:], ask, keep_tail=VERBATIM_CHARS,
        label="conversation")
    return f"<conversation>\n{conversation}\n</conversation>"


def _json_object(text: str) -> dict[str, Any]:
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if not match:
        return {}
    try:
        value = json.loads(match.group(0))
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _text(value: Any, limit: int) -> str:
    return str(value).strip()[:limit].strip() if isinstance(value, (str, int, float)) else ""


def parse_prepared(answer: str) -> dict[str, Any]:
    """The prepared content in the model's `answer`, bounded as the preview and the start
    request accept it."""
    data = _json_object(answer)
    task = _text(data.get("task"), TASK_CHARS)
    if not task:
        raise PreparationError("The LLM did not write a task description.")
    kind = _text(data.get("kind"), 40).lower().replace("-", "_").replace(" ", "_")
    if kind not in KINDS:
        raise PreparationError("The LLM did not propose a kind of task.")
    requirements = []
    listed = data.get("requirements")
    for item in listed if isinstance(listed, list) else []:
        if not isinstance(item, dict):
            continue
        title = _text(item.get("title"), TITLE_CHARS)
        description = _text(item.get("description"), DESCRIPTION_CHARS)
        if not title and not description:
            continue
        category = _text(item.get("category"), 20).lower().replace("-", "_")
        priority = _text(item.get("priority"), 10).lower()
        requirements.append({
            "title": title or description[:TITLE_CHARS],
            "description": description or title,
            "category": category if category in CATEGORIES else "functional",
            "priority": priority if priority in PRIORITIES else "should",
        })
        if len(requirements) >= MAX_REQUIREMENTS:
            break
    return {"task": task, "kind": kind, "requirements": requirements}
