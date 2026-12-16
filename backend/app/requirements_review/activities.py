"""One round of the requirements review: the LLM checks the requirements for
contradictions between them and with the existing service's requirements, and for a change
to an existing service, for criteria no test of its delivery can decide."""

import json
import re
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage
from temporalio import activity
from temporalio.exceptions import ApplicationError

from app.asyncio_utils import run_sync
from app.config import GENERATED_CODE_DIR
from app.github.checkout import CheckoutError, checkout_path
from app.llm.graph import final_reply, get_message_graph, native_session
from app.llm.model import get_model
from app.llm.questions import normalize_questions
from app.requirements.lookup import _read_checkout_requirements, canonical_id
from app.requirements_review.models import (
    CONTRADICTION_PREFIX, MAX_CONTRADICTIONS, OBSERVED_KINDS, Contradiction,
    ReviewRoundInput, ReviewRoundResult, is_onboarding,
)
from app.skills.service import AgentSkills, agent_skills
from app.temporal.tracing import trace_activity
from app.llm.limits import AGENT_RECURSION_LIMIT
from app.tracing import langchain_config

# Bounds of what the reviewer receives.
SECTION_CHARS = 60000
SUMMARY_CHARS = 1000
# How often the reviewer is asked again when its answer cannot be read.
ATTEMPTS = 2

PROMPT = f"""You review the requirements of a software task for contradictions. A
contradiction is a pair (or group) of requirements that cannot all hold at once, such as
two requirements that demand incompatible behaviour, limits or technologies, or a new
requirement that conflicts with a requirement of the existing service. Gaps, vague wording,
missing detail, style and priorities are not contradictions: report only real conflicts,
and never invent one.

Check the task's requirements against each other and against the existing service's
requirements listed, if any. When you are told the contradictions of the previous round and
the user's answers, take the answers as how the user meant to resolve them, and use the
list of changes since that round to see whether they were resolved. When you are also told
what the interview said since those questions, the user's later messages there take
precedence over their answers: they may have revised how a contradiction is resolved. A
requirement's rationale counts as part of it. Report a contradiction that still holds
again, with "same_as" set to its earlier ID; a resolved one is not reported.

Report at most {MAX_CONTRADICTIONS} contradictions, the most serious first. For each one,
write the question the user is asked on how to resolve it, with 2 to 6 short, distinct
options (never an "Other" option: the user can always write their own answer).

Answer with JSON alone, no Markdown fence and no other text, in this form:
{{"contradictions": [{{"same_as": "C-1 or null", "kind": "contradiction",
"summary": "What contradicts what, and why.", "requirement_ids": ["FR-1", "FR-4"],
"question": {{"question": "How should ...?", "options": ["...", "..."]}}}}]}}
An empty list means the requirements are free of contradictions. Never reveal credentials
or secrets."""


ONBOARDING_NOTE = """This task onboards an existing repository: its requirements record
what the existing code does now, since the contract tests run against that code. A
requirement that states the current behaviour and notes, in its description or rationale,
the behaviour the user wants instead as a known bug to fix later is consistent: it is no
contradiction, neither with the user's answer asking for that behaviour nor with another
requirement that states the intended behaviour as such."""


# For a change to an existing service: its delivery routes each criterion to a suite that
# can observe it before it changes anything (app.routing), and stops at one none can.
OBSERVABILITY_NOTE = """This task changes an existing service. Its delivery proves each
requirement with tests that see the project only from outside: HTTP contract tests of its
API, component tests that call a function or class of its code in-process, browser tests of
a page of its user interface, and the tests of surfaces the repository declares (such as a
command-line tool). A requirement none of them can decide stops the delivery before
anything is changed. So also report each requirement that states behaviour only a file no
test runs would show, such as what a shell script, a Dockerfile, CI configuration or the
inside of a container must contain or do, or that says where or how to change the code
instead of what must hold afterwards. Report it with "kind": "unobservable" and its ID
alone in "requirement_ids". Its summary says why no test can decide it; its question asks
the user how to restate it, with options that state the same need as behaviour a test can
see, such as the result of the code that uses the script's output, or dropping the
requirement. Requirements stated as HTTP responses, pages, or what a function or class of
the code returns or does are observable, and technical constraints (category "technical")
are not behaviour: never report those. A requirement reported this way that the user has
since restated as observable behaviour is resolved. Every other finding has "kind":
"contradiction"."""


def checks_observability(round_input: ReviewRoundInput) -> bool:
    """Whether the round also reports requirements no test of the delivery can decide: for
    a change to an existing service, not an onboarding, whose requirements record what
    the existing code does."""
    return round_input.kind in OBSERVED_KINDS and not is_onboarding(round_input.session_id)


SYSTEM_PROMPT = """You are the requirements reviewer of a software task: you check its
requirements for contradictions and answer in the JSON form the user's message asks for."""


async def _skills(session_id: str) -> AgentSkills:
    """The skills and root AGENTS.md of the reviewed session's checkout, with the global
    skills selected for the requirements review stage; only the global skills when the
    session has no checkout."""
    try:
        root = checkout_path(GENERATED_CODE_DIR, session_id) if session_id else None
    except CheckoutError:
        root = None
    return await agent_skills(root, "requirements_review")


def _requirement_line(item: Any) -> str:
    if not isinstance(item, dict):
        return ""
    text = " ".join(str(item.get("description", "")).split())
    rationale = " ".join(str(item.get("rationale") or "").split())
    if rationale:
        text += f" Rationale: {rationale}"
    return f'- {item.get("id", "")} ({item.get("priority", "")}): {item.get("title", "")} - {text}'


def _bounded(text: str) -> str:
    return text if len(text) <= SECTION_CHARS else text[:SECTION_CHARS] + "\n…"


def _section(title: str, items: list[Any]) -> str:
    lines = [line for line in (_requirement_line(item) for item in items) if line]
    return f"{title}\n" + _bounded("\n".join(lines) if lines else "(none)")


def _diff_text(diff: dict[str, Any]) -> str:
    lines = [_requirement_line(item).replace("- ", "- added: ", 1)
             for item in diff.get("added") or []]
    for change in diff.get("changed") or []:
        lines.append(_requirement_line(change.get("before")).replace("- ", "- before: ", 1))
        lines.append(_requirement_line(change.get("after")).replace("- ", "  after: ", 1))
    lines += [_requirement_line(item).replace("- ", "- removed: ", 1)
              for item in diff.get("removed") or []]
    return _bounded("\n".join(lines) if lines else "(nothing changed)")


def _previous_text(previous: list[dict[str, Any]]) -> str:
    lines = []
    for item in previous:
        question = (item.get("question") or {}).get("question", "")
        answer = item.get("answer")
        unobservable = " unobservable" if item.get("kind") == "unobservable" else ""
        lines.append(
            f'- {item.get("id")}{unobservable} ({", ".join(item.get("requirement_ids") or [])}): '
            f'{item.get("summary")}\n  Question: {question}\n  '
            + (f"User's answer: {answer}" if answer else
               "Unanswered: the user dropped the question and may have changed the "
               "requirements instead."))
    return "\n".join(lines) if lines else "(none)"


def _since_text(messages: list[dict[str, str]]) -> str:
    names = {"user": "User", "assistant": "Interviewer"}
    return _bounded("\n\n".join(
        f'{names.get(item.get("role", ""), "User")}: {item.get("content", "")}'
        for item in messages))


def review_prompt(round_input: ReviewRoundInput, existing: list[Any]) -> str:
    parts = [PROMPT, *([ONBOARDING_NOTE] if is_onboarding(round_input.session_id) else []),
             *([OBSERVABILITY_NOTE] if checks_observability(round_input) else []),
             f"Review round {round_input.round}.",
             _section("The task's requirements:", list(round_input.requirements)),
             _section("The existing service's requirements (not retired by the task):",
                      list(existing))]
    if round_input.round > 1 or round_input.previous:
        parts.append("The contradictions of the previous round:\n"
                     + _previous_text(round_input.previous))
    if round_input.interview_since:
        parts.append("What the interview said since those questions, oldest first (the "
                     "user's later messages take precedence over their answers above):\n"
                     + _since_text(round_input.interview_since))
    if round_input.diff is not None:
        parts.append("What changed in the task's requirements since the previous round:\n"
                     + _diff_text(round_input.diff))
    return "\n\n".join(parts)


_FENCE = re.compile(r"^```[a-zA-Z]*\s*|\s*```$")


def _payload(text: str) -> Any:
    """The JSON object of the reviewer's answer."""
    text = _FENCE.sub("", str(text or "").strip()).strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < start:
        raise ValueError("The reviewer answered without a JSON object.")
    return json.loads(text[start:end + 1])


def parse_contradictions(text: str, round_input: ReviewRoundInput,
                         known_ids: set[str]) -> ReviewRoundResult:
    """The round's result from the reviewer's answer: contradictions with stable IDs (one
    reported again keeps its earlier ID, a new one gets the next number), conflicting
    requirement IDs in canonical form and known to the task, and well-formed questions.
    An unobservable requirement is kept only when the round checks for those, and with
    its single requirement. Raises ValueError when the answer cannot be read."""
    payload = _payload(text)
    raw = payload.get("contradictions") if isinstance(payload, dict) else None
    if not isinstance(raw, list):
        raise ValueError("The reviewer's answer has no list of contradictions.")
    earlier = {str(item.get("id")) for item in round_input.previous if item.get("id")}
    used: set[str] = set()
    number = max(1, int(round_input.next_number or 1))
    observed = checks_observability(round_input)
    found: list[Contradiction] = []
    for item in raw:
        if len(found) >= MAX_CONTRADICTIONS:
            break
        if not isinstance(item, dict):
            continue
        summary = " ".join(str(item.get("summary") or "").split())[:SUMMARY_CHARS]
        ids = []
        for value in item.get("requirement_ids") or []:
            canonical = canonical_id(value)
            if canonical and (not known_ids or canonical in known_ids) and canonical not in ids:
                ids.append(canonical)
        try:
            question = normalize_questions([item.get("question")])[0]
        except ValueError:
            continue
        if not summary or not ids:
            continue
        unobservable = str(item.get("kind") or "").strip().lower() == "unobservable"
        if unobservable and not observed:
            continue
        same = str(item.get("same_as") or "").strip().upper()
        if same in earlier and same not in used:
            identifier = same
        else:
            identifier = f"{CONTRADICTION_PREFIX}{number}"
            number += 1
        used.add(identifier)
        found.append({"id": identifier, "summary": summary,
                      "requirement_ids": ids[:1] if unobservable else ids,
                      "question": question,
                      "kind": "unobservable" if unobservable else "contradiction"})
    return ReviewRoundResult(round=round_input.round, contradictions=found,
                             next_number=number)


@activity.defn
@trace_activity('review-requirements', feature='requirements-review',
                input_parameter='round_input')
async def review_requirements(round_input: ReviewRoundInput) -> ReviewRoundResult:
    """Run one round of the review with the requirements_review model settings."""
    existing = list(round_input.existing)
    if round_input.read_existing:
        existing = list(await run_sync(_read_checkout_requirements, round_input.session_id))
    known = {canonical_id(item.get("id")) for item in [*round_input.requirements, *existing]
             if isinstance(item, dict)}
    known_ids = {item for item in known if item}
    prompt = review_prompt(round_input, existing)
    skills = await _skills(round_input.session_id)
    try:
        model = await get_model("requirements_review")
    except ValueError as exc:
        raise ApplicationError(f"The reviewer's model is not configured: {exc}",
                               non_retryable=True) from None
    problem = "The reviewer could not be reached."
    for attempt in range(ATTEMPTS):
        try:
            graph = get_message_graph(skills.tools, model=model)
            async with native_session(model):
                result = await graph.ainvoke(
                    {"messages": [SystemMessage(content=SYSTEM_PROMPT + skills.guidance),
                                  HumanMessage(content=prompt)]},
                    config=langchain_config(recursion_limit=AGENT_RECURSION_LIMIT,
                                            run_name="review-requirements"),
                )
        except Exception as exc:  # noqa: BLE001 - retried by Temporal
            activity.logger.warning("Requirements review round %d failed: %s",
                                    round_input.round, type(exc).__name__)
            raise ApplicationError("The reviewer could not be reached.") from None
        try:
            parsed = parse_contradictions(final_reply(result["messages"]), round_input,
                                          known_ids)
        except (ValueError, TypeError, AttributeError) as exc:
            problem = f"The reviewer's answer could not be read: {exc}"
            activity.logger.warning("Requirements review round %d (attempt %d): %s",
                                    round_input.round, attempt + 1, problem)
            continue
        activity.logger.info("Requirements review round %d found %d contradictions",
                             round_input.round, len(parsed.contradictions))
        return parsed
    raise ApplicationError(problem)
