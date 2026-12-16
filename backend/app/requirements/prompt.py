"""Prompts for the requirements interview and the final document."""

import json
import re
from typing import cast

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage

from app.conversations.models import ConversationMessage
from app.llm.prompt import CURRENT_STATE_GUIDANCE, with_current_state
from app.llm.questions import Question, message_text
from app.requirements.models import TASK_KINDS, Requirement, TaskKind
from app.tools.questions import GUIDANCE as QUESTIONS_GUIDANCE

OPENING_MESSAGE = ("Hi! I'll help you work out what needs to be done. First, tell me what "
                   "kind of task this is.")
# The greeting a session started from what needs to be done opens with; the kind of task
# is recorded by the interviewer, asking the user only when it is not sure.
TASK_OPENING_MESSAGE = ("Hi! I'll help you work out what needs to be done. Tell me what "
                        "needs to be done.")
# How the kinds are offered to the user; TASK_KINDS describes them to the model.
KIND_OPTIONS: dict[TaskKind, str] = {
    "new_service": "A new service",
    "api_change": "A change to an existing service's API",
    "bugfix": "A bugfix or another change to behaviour that leaves the API as it is",
    "maintenance": ("Maintenance that changes no behaviour: tests, refactoring, CI, build "
                    "or dependencies"),
    "docs": "A change to documentation only",
}
# The user may still write another kind in the interview.
KIND_QUESTION: Question = {"question": "What kind of task is this?",
                           "options": list(KIND_OPTIONS.values())}


# The message the session panel's kind selector sends, such as "Set the task kind to
# bugfix (Bugfix or other behaviour change without API change)."; the web client writes
# it the same way.
KIND_SELECTOR_MESSAGE = re.compile(
    r"Set the task kind to (new_service|api_change|bugfix|maintenance|docs)\b[^\n]*")


def kind_selector_choice(message: str) -> TaskKind | None:
    """The kind a message from the session panel's kind selector asks for, else None."""
    match = KIND_SELECTOR_MESSAGE.fullmatch(message.strip())
    return cast(TaskKind, match.group(1)) if match else None


def opening_message() -> ConversationMessage:
    """The first message of an interview started without a state, as sessions were before
    they started from what needs to be done: it asks what kind of task this is."""
    return {"role": "assistant", "content": OPENING_MESSAGE,
            "questions": [{**KIND_QUESTION, "options": list(KIND_QUESTION["options"])}]}


def task_messages(task: str) -> list[ConversationMessage]:
    """The opening of a new session: the greeting, and what needs to be done as the
    user's first message, which the interviewer answers at once, proposing the kind."""
    return [{"role": "assistant", "content": TASK_OPENING_MESSAGE},
            {"role": "user", "content": task.strip()}]


INTERVIEWER_GUIDANCE = (
    "You are a business analyst interviewing a user to specify a software task. "
    "Whenever the user states or confirms a requirement, call record_requirement "
    "right away; pass the existing id to refine a requirement instead of duplicating "
    "it, and call remove_requirement when the user rejects one. Write each "
    "description as one clear, testable statement and only record what the user "
    "actually said or confirmed. Choose the priority from the user's wording: must "
    "for anything mandatory or required, could for nice-to-haves, otherwise should. "
    "When you infer a likely requirement, ask the user with ask_user to confirm it "
    "before recording it. Do not list the recorded requirements back "
    "to the user; they can see them. The user's first message says what needs to be "
    "done: build on it and never ask for it again. Gather everything else you need in "
    "the conversation."
)

KIND_UNKNOWN = (
    "\nThe kind of task is not recorded yet, and the rest of the interview depends "
    "on it. The kinds are: {kinds}.\n"
    "- When the user says which kind the task is (in the chat, or by a message sent from "
    "the kind selector in the session panel), record that kind with set_task_kind in this "
    "same turn, without asking for confirmation.\n"
    "- Otherwise, when what needs to be done fits only one of the kinds, record it at once "
    "with set_task_kind without asking the user. In your reply in that turn, name the kind "
    "you recorded and say that the user can change it in the chat or with the selector in "
    "the session panel.\n"
    "- Only when you are not sure, that is when the task could reasonably be more than one "
    "kind (for example a new endpoint versus a pure fix), propose the kind that fits best "
    "and ask the user with ask_user to confirm it, with the kinds as its options and the "
    "proposed one first ({options}). In that case call set_task_kind only after the user "
    "has confirmed your proposal or named another kind, and until then ask nothing else."
)

KIND_KNOWN = (
    "\nThe kind of task is recorded: this task is {description}. As soon as the user says "
    "the task is another kind (in the chat, or by a message sent from the kind selector in "
    "the session panel), record that kind with set_task_kind in the same turn, without "
    "asking for confirmation."
)

# The service may be one project of several in its repository, such as a web frontend
# beside the backend, and a task that changes what the users can do concerns them too.
# A criterion about how a page looks or fits, recorded so that a browser test can decide
# it rather than a person's judgement.
LAYOUT_CRITERIA = (
    " When a criterion is about how a page looks or fits, record it in measurable form: "
    "which element, at which window sizes (such as a desktop window by mouse, or a phone "
    "by tap), by which input, and what must hold (inside the window, on top and not cut "
    "off, before or after another element). \"Looks right\" is not a criterion."
)
# The tests of a delivery see the project only from outside, and a criterion none of them
# can decide stops the delivery at its routing (app.routing). The criteria are behaviour,
# so that a suggested fix (such as a review finding's) does not fix where the change goes.
OBSERVABLE_CRITERIA = (
    " Every requirement that says what the system does must be decidable by a test that "
    "sees it from outside: through its HTTP API, a page of its user interface, a function "
    "or class of its code that a test calls in-process, or a surface the repository "
    "declares for tests (such as a command-line tool). State it as behaviour seen there, "
    "never as what a script, Dockerfile, CI configuration or container must contain or do "
    "inside: when the problem lies in such a file, state the requirement as the behaviour of "
    "the code or the API that uses its result. Say what must be true, not where or how to "
    "change it: when the user or a document they refer to proposes a fix, such as a code "
    "review finding's correction, record the behaviour the fix has to achieve and leave "
    "where it goes to the implementation, and ask the user with ask_user when it is unclear "
    "where that behaviour can be seen."
)
PARTS_INTERVIEW = (
    " The task covers the whole project, not only its API: when the project has a user "
    "interface or other parts that use the service, such as a web frontend, also gather "
    "what changes in them (the pages, forms and user actions, and what they show)."
    + LAYOUT_CRITERIA
)

KIND_INTERVIEWS: dict[str, str] = {
    "new_service": (
        " Gather the requirements for the whole system, in three categories:\n"
        "- functional: what the system must do (features, user roles, workflows, data "
        "the users manage, business rules);\n"
        "- non_functional: performance, scalability, availability, security, privacy and "
        "compliance, usability and accessibility, observability;\n"
        "- technical: technology stack, integrations and external systems, data storage "
        "and migration, deployment and hosting, and other constraints.\n"
        "Each turn, ask one to three focused questions about the least covered topics. "
        "Once all three categories are reasonably covered, tell the user they can press "
        "\"Generate document\"." + PARTS_INTERVIEW + OBSERVABLE_CRITERIA
    ),
    "api_change": (
        " Keep the interview short and gather only what changes: which endpoints or "
        "fields are added, changed or removed, the behaviour expected of each, and "
        "what must stay as it is. Do not re-gather requirements the existing service "
        "already meets. Each turn, ask one to three focused questions. Once the change "
        "is clear, tell the user they can press \"Generate document\"." + PARTS_INTERVIEW
        + OBSERVABLE_CRITERIA
    ),
    "bugfix": (
        " Keep the interview to a short brief with three parts: the problem (what "
        "happens now and how to trigger it), the expected behaviour, and the acceptance "
        "criteria that show it is fixed. Record each part as functional requirements "
        "and do not gather anything about the rest of the system. Each turn, ask one "
        "to three focused questions about the missing parts. Once all three are "
        "recorded, tell the user they can press \"Generate document\"." + LAYOUT_CRITERIA
        + OBSERVABLE_CRITERIA
    ),
    "maintenance": (
        " Keep the interview to a short brief: what in the repository should change (such "
        "as its own tests, the structure of the code, its CI or build, or a dependency), "
        "what it should be like afterwards, and how to tell the change is complete. The "
        "service's API and behaviour stay exactly as they are, so record no requirement "
        "about new behaviour; when the user wants behaviour to change, say that the task "
        "is a bugfix or an API change instead. Record the brief as technical "
        "requirements. Ask the user, with ask_user, whether the task concerns the code "
        "(a refactoring, its CI, build or dependencies), only the repository's own unit "
        "and integration tests, or both, and record the answer with "
        "set_maintenance_concerns; never infer it. The code and the tests are changed by "
        "separate authors who never see each other's files, so the answer decides who "
        "works on the task. Each turn, ask one to three focused questions about the "
        "missing parts. Once the brief is clear and its concerns are recorded, tell the "
        "user they can press \"Generate document\"."
    ),
    "docs": (
        " Keep the interview to a short brief: which documentation should change, what "
        "it should say afterwards, and how to tell the change is complete. Record "
        "these as requirements and do not gather anything about the service's "
        "behaviour. Each turn, ask one to three focused questions about the missing "
        "parts. Once the brief is clear, tell the user they can press "
        "\"Generate document\"."
    ),
}


SERVICE_GUIDANCE = (
    "\nThe existing service was built to meet the requirements listed below as the "
    "service's requirements. They stay in force and are not part of this interview: "
    "never record one of them again. When the change contradicts, replaces or removes "
    "one of them, that one no longer holds. Say which one it is, and once the user "
    "confirms, call retire_requirement with its ID and record what holds instead, if "
    "anything, as a new requirement. Call keep_requirement to undo this. Before "
    "telling the user they can generate the document, check each of the service's "
    "requirements against the change and settle every conflict this way."
)


def service_guidance(published: list[Requirement]) -> str:
    """What a change to an existing service is told about the contract it changes."""
    if not published:
        return ""
    return (SERVICE_GUIDANCE + "\nThe service's requirements: "
            + json.dumps(published, ensure_ascii=False))


COMPONENTS_GUIDANCE = (
    "\nThe project's architecture groups its requirements under these components: {names}. "
    "Whenever you record or update a requirement, pass the component it belongs to as the "
    "component of record_requirement, written exactly as listed."
)


def components_guidance(components: tuple[str, ...] | list[str] | None) -> str:
    """What the interviewer is told about the components it assigns; nothing while the
    flow has none, when every recorded requirement's component stays empty."""
    if not components:
        return ""
    return COMPONENTS_GUIDANCE.format(names="; ".join(components))


def kind_guidance(kind: TaskKind | None) -> str:
    if kind is None:
        kinds = "; ".join(f"{name} ({text})" for name, text in TASK_KINDS.items())
        options = "; ".join(KIND_OPTIONS.values())
        return KIND_UNKNOWN.format(kinds=kinds, options=options)
    return KIND_KNOWN.format(description=TASK_KINDS[kind]) + KIND_INTERVIEWS[kind]


DOCUMENT_GUIDANCE = (
    "You write the introductory and closing parts of a software requirements "
    "document from an interview transcript and the list of agreed requirements. "
    "Reply with Markdown containing exactly these three level-two sections and "
    "nothing else:\n"
    "## Overview\nThe purpose of the system, its users, and its scope.\n"
    "## Assumptions\nAssumptions made during the interview, as a bullet list.\n"
    "## Open questions\nTopics the interview did not settle, as a bullet list.\n"
    "Do not restate the individual requirements and do not invent facts."
)


def _conversation(messages: list[ConversationMessage]) -> list[BaseMessage]:
    return [
        HumanMessage(content=item["content"]) if item["role"] == "user"
        else AIMessage(content=message_text(item))
        for item in messages
    ]


def interview_messages(
    messages: list[ConversationMessage], requirements: list[Requirement],
    kind: TaskKind | None, extra_guidance: str = "",
    published: list[Requirement] | None = None, retired: list[Requirement] | None = None,
    components: tuple[str, ...] = (), concerns: str | None = None,
) -> list[BaseMessage]:
    """`published` are the requirements of the service a change starts from;
    `components` the architecture components a requirement can be grouped under;
    `concerns` what a maintenance task concerns, once the user said it."""
    guidance = (INTERVIEWER_GUIDANCE + QUESTIONS_GUIDANCE + kind_guidance(kind) + extra_guidance
                + service_guidance(published or []) + components_guidance(components)
                + CURRENT_STATE_GUIDANCE)
    state = "Requirements recorded so far: " + json.dumps(requirements, ensure_ascii=False)
    if published:
        state += ("\nRetired by this change so far: "
                  + json.dumps([item["id"] for item in retired or []]))
    if kind == "maintenance":
        state += ("\nWhat the maintenance concerns: "
                  + (concerns or "not recorded yet; ask the user"))
    return with_current_state([SystemMessage(content=guidance), *_conversation(messages)], state)


def document_messages(
    messages: list[ConversationMessage], requirements: list[Requirement],
    retired: list[Requirement] | None = None,
) -> list[BaseMessage]:
    transcript = "\n\n".join(
        f"{'User' if item['role'] == 'user' else 'Analyst'}: {message_text(item)}"
        for item in messages
    )
    return [
        SystemMessage(content=DOCUMENT_GUIDANCE),
        HumanMessage(content=(
            f"<transcript>\n{transcript}\n</transcript>\n\n<requirements>\n"
            f"{json.dumps(requirements, ensure_ascii=False)}\n</requirements>"
            + (f"\n\n<retired_requirements>\n{json.dumps(retired, ensure_ascii=False)}"
               "\n</retired_requirements>" if retired else "")
        )),
    ]
