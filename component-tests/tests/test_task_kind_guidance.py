"""The requirements interviewer's instructions about the kind of task.

Seam: app.requirements.prompt (interview_messages, kind_guidance). Both are pure: they
build the instructions the LLM interviewer gets, so the tests read the SystemMessage
interview_messages builds and the text kind_guidance returns. They show what the
interviewer is told, not the model's choice.
"""
from __future__ import annotations

import re
from typing import get_args

from langchain_core.messages import SystemMessage

from app.conversations.models import ConversationMessage
from app.requirements.models import Requirement, TaskKind
from app.requirements.prompt import interview_messages, kind_guidance

CONVERSATION: list[ConversationMessage] = [
    {"role": "user", "content": "Add a status field to the GET /widgets response."},
]
RECORDED: list[Requirement] = [{
    "id": "FR-1", "category": "functional", "priority": "must",
    "title": "Widget status", "description": "GET /widgets returns each widget's status.",
}]

# Words of an instruction to record the kind straight away, without a confirmation question.
NO_QUESTION = re.compile(
    r"without (first )?(asking|a confirmation|any confirmation|confirmation|confirming|"
    r"a question|asking for confirmation|waiting for confirmation)"
    r"|no confirmation|not ask (the user )?(for|to confirm)|don't ask|do not ask|"
    r"at once|immediately|right away|straight away|directly", re.IGNORECASE)
# Words saying the task fits a single kind.
ONE_KIND = re.compile(
    r"only one|a single|exactly one|one kind|single kind|unambiguous|clearly|obvious|"
    r"one of the (four )?kinds|fits", re.IGNORECASE)
# Words saying the task could be more than one kind.
UNSURE = re.compile(
    r"more than one|several kinds|two kinds|unsure|not sure|uncertain|ambiguous|"
    r"could (reasonably )?be|either", re.IGNORECASE)
# Words of the user saying which kind the task is.
USER_NAMES = re.compile(
    r"user (says|said|names|named|tells|told|states|stated|asks|asked|chooses|chose|picks|"
    r"picked|selects|selected|sets|set|wants|changes|changed)|selector", re.IGNORECASE)
# Words of the interviewer's own reply to the user (never the user's own statements or answers).
INTERVIEWER_REPLY = re.compile(
    r"(?<!user )(?<!user's )(?<!users )\b(reply|replies|respond|responds|response|answer)\b"
    r"|tell(s)? the user|let(s)? the user know|inform(s)? the user|mention(s)? to the user"
    r"|say(s)? to the user|notif(y|ies) the user", re.IGNORECASE)
# Words of the interviewer recording the kind itself.
RECORDING = re.compile(r"set_task_kind|\brecord(s|ed|ing)?\b", re.IGNORECASE)
# The statement that the user can change the kind in the chat or with the panel's selector.
CHANGE_BY_HAND = re.compile(
    r"(?=.*\bchang)(?=.*(chat|conversation|message))(?=.*selector)(?=.*panel)",
    re.IGNORECASE | re.DOTALL)


def _system_text(kind: TaskKind | None) -> str:
    messages = interview_messages(CONVERSATION, list(RECORDED), kind)
    assert messages, "interview_messages returned no messages"
    first = messages[0]
    assert isinstance(first, SystemMessage), \
        f"the first message is a {type(first).__name__}, not the interviewer's SystemMessage"
    content = first.content
    assert isinstance(content, str)
    return content


def _windows(text: str) -> list[str]:
    """Each sentence of the instructions together with the one after it."""
    sentences = [part.strip() for part in re.split(r"(?<=[.!?])\s+|\n+", text) if part.strip()]
    return [" ".join(sentences[index:index + 2]) for index in range(len(sentences))]


def _find(text: str, *patterns: re.Pattern[str] | str) -> list[str]:
    compiled = [re.compile(p, re.IGNORECASE) if isinstance(p, str) else p for p in patterns]
    return [window for window in _windows(text) if all(p.search(window) for p in compiled)]


class TestKindNotRecordedYet:
    """With no kind recorded, the interviewer decides whether to ask about it."""

    def test_records_a_clear_kind_without_asking_and_asks_only_when_unsure(self) -> None:
        # requirement: FR-270
        guidance = kind_guidance(None)
        system = _system_text(None)
        assert guidance.strip(), "kind_guidance(None) is empty"
        assert guidance in system, "the instructions do not contain kind_guidance(None)"

        for text in (guidance, system):
            # A task that fits only one kind: recorded with set_task_kind without asking.
            assert _find(text, "set_task_kind", NO_QUESTION, ONE_KIND), (
                "the instructions do not tell the interviewer to record a kind that fits the "
                "task alone with set_task_kind without asking the user:\n" + guidance)
            # A task that could be more than one kind: confirm with ask_user first.
            assert _find(text, "ask_user", UNSURE), (
                "the instructions do not tell the interviewer to ask with ask_user only when "
                "the task could be more than one kind:\n" + guidance)
            assert _find(text, "set_task_kind", r"confirm|names? another|named another"), (
                "the instructions do not say that an unsure kind is recorded only after the "
                "user confirms it or names another:\n" + guidance)

    def test_reply_names_the_recorded_kind_and_how_to_change_it(self) -> None:
        # requirement: FR-271
        guidance = kind_guidance(None)
        system = _system_text(None)
        assert guidance in system, "the instructions do not contain kind_guidance(None)"

        for text in (guidance, system):
            windows = _windows(text)
            # Windows telling the interviewer to report, in its own reply, a kind it recorded.
            told = [index for index, window in enumerate(windows)
                    if INTERVIEWER_REPLY.search(window) and RECORDING.search(window)
                    and re.search(r"\bkinds?\b", window, re.IGNORECASE)]
            assert told, ("the instructions do not tell the interviewer to say in its own reply "
                          "which kind it recorded:\n" + guidance)
            # In that window or the next: the user can change it in the chat or the selector.
            nearby = {neighbour for index in told for neighbour in (index, index + 1)
                      if neighbour < len(windows)}
            assert any(CHANGE_BY_HAND.search(windows[index]) for index in nearby), (
                "the instructions do not tell the interviewer to say, with the kind it "
                "recorded, that the user can change it in the chat or with the selector in the "
                "session panel:\n" + guidance)

    def test_a_kind_the_user_names_is_recorded_in_the_same_turn(self) -> None:
        # requirement: FR-272
        guidance = kind_guidance(None)
        system = _system_text(None)
        assert guidance in system, "the instructions do not contain kind_guidance(None)"
        for text in (guidance, system):
            assert _find(text, "set_task_kind", USER_NAMES,
                         re.compile(NO_QUESTION.pattern + r"|same turn", re.IGNORECASE)), (
                "with no kind recorded, the instructions do not tell the interviewer to record "
                "a kind the user names with set_task_kind in the same turn without asking for "
                "confirmation:\n" + guidance)


class TestKindAlreadyRecorded:
    """With a kind recorded, the user can still change it by naming another."""

    def test_a_kind_the_user_names_replaces_the_recorded_one_at_once(self) -> None:
        # requirement: FR-272
        for kind in get_args(TaskKind):
            guidance = kind_guidance(kind)
            system = _system_text(kind)
            assert guidance.strip(), f"kind_guidance({kind!r}) is empty"
            assert guidance in system, f"the instructions do not contain kind_guidance({kind!r})"
            for text in (guidance, system):
                assert _find(text, "set_task_kind", USER_NAMES,
                             re.compile(NO_QUESTION.pattern + r"|same turn", re.IGNORECASE)), (
                    f"with the kind {kind!r} recorded, the instructions do not tell the "
                    "interviewer to record another kind the user names with set_task_kind in "
                    "the same turn without a confirmation question:\n" + guidance)
