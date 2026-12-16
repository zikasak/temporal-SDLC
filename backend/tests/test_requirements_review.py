"""What a round of the requirements review tells the reviewer of the interview so far: the
round's prompt is the reviewer's only view of how the user resolved earlier contradictions."""

import pytest

import json

from app.requirements_review.activities import (
    OBSERVABILITY_NOTE, ONBOARDING_NOTE, parse_contradictions, review_prompt,
)
from app.requirements_review.models import (
    RequirementsReview, ReviewRoundInput, contradiction_message, interview_since,
    previous_round, requirements_diff,
)

QUESTION = {"question": "What should an unauthenticated POST /kosync/users/create return?",
            "options": ["403 always", "401 like the other protected routes"]}
CONTRADICTION = {"id": "C-1", "summary": "FR-52 says 403 always; FR-1 says 401.",
                 "requirement_ids": ["FR-1", "FR-52"], "question": QUESTION}
FR_52 = {"id": "FR-52", "category": "functional", "priority": "must",
         "title": "KOSync registration is blocked",
         "description": "Authenticated requests get 403; unauthenticated ones get 401."}


def next_round(session_id: str, review: RequirementsReview, messages: list,
               requirements: list) -> ReviewRoundInput:
    """The next round's input, built from the review and the interview as the interview's
    workflow builds it."""
    return ReviewRoundInput(
        session_id=session_id, round=review.round + 1, requirements=requirements,
        diff=requirements_diff(review.reviewed, requirements),
        previous=previous_round(review), interview_since=interview_since(review, messages))


def test_a_later_reply_revising_an_answer_reaches_the_next_round():
    # The user answered the review's question, the interviewer then asked its own
    # question about it, and the user settled on something else. The next round must see
    # that, or it asks the same question again and again.
    review = RequirementsReview(round=2, remaining=[CONTRADICTION], answers=["403 always"],
                                reviewed=[FR_52])
    messages = [
        {"role": "user", "content": "Onboard it."},
        contradiction_message([CONTRADICTION]),
        {"role": "user", "content": f"{QUESTION['question']}\n→ 403 always"},
        {"role": "assistant", "content": "The code answers 401 without credentials.",
         "questions": [{"question": "How should the contract record this?",
                        "options": ["As the code behaves now", "As you intend"]}]},
        {"role": "user", "content": "How should the contract record this?\n"
                                    "→ As the code behaves now, with a known-bug note"},
        {"role": "assistant", "content": "FR-52 keeps the current behaviour."},
    ]

    prompt = review_prompt(next_round("onboarding-session-1", review, messages, [FR_52]), [])

    assert "User's answer: 403 always" in prompt
    since = prompt.index("What the interview said since those questions")
    assert prompt.index("As the code behaves now, with a known-bug note", since) > since
    assert prompt.index("Interviewer: FR-52 keeps the current behaviour.", since) > since
    # The message that asked the review's questions is not repeated as a later one.
    assert "FR-52 says 403 always; FR-1 says 401." not in prompt[since:]


def test_a_rationale_only_change_shows_in_the_requirements_and_the_diff():
    # A known-bug note lives in the rationale; a round that cannot see it reports the
    # requirement as unchanged and the contradiction as unresolved.
    noted = {**FR_52, "rationale": "Known bug: the user wants 403 for everyone."}
    review = RequirementsReview(round=1, remaining=[CONTRADICTION], answers=["403 always"],
                                reviewed=[FR_52])

    prompt = review_prompt(next_round("onboarding-session-1", review, [], [noted]), [])

    changes = prompt[prompt.index("What changed in the task's requirements"):]
    assert "- before: FR-52" in changes
    after = next(line for line in changes.splitlines() if line.startswith("  after: FR-52"))
    assert after.endswith("Rationale: Known bug: the user wants 403 for everyone.")
    assert "nothing changed" not in changes


@pytest.mark.parametrize(("session_id", "told"), [("onboarding-session-1", True),
                                                  ("requirements-session-1", False)])
def test_only_an_onboarding_is_reviewed_as_recording_the_existing_code(session_id, told):
    prompt = review_prompt(ReviewRoundInput(session_id=session_id, round=1,
                                            requirements=[FR_52]), [])
    assert (ONBOARDING_NOTE in prompt) is told


@pytest.mark.parametrize(("session_id", "kind", "told"), [
    ("requirements-session-1", "bugfix", True),
    ("requirements-session-1", "api_change", True),
    ("requirements-session-1", "new_service", False),
    ("requirements-session-1", "maintenance", False),
    ("onboarding-session-1", None, False),
])
def test_only_a_change_is_reviewed_for_criteria_no_test_can_decide(session_id, kind, told):
    prompt = review_prompt(ReviewRoundInput(session_id=session_id, round=1,
                                            requirements=[FR_52], kind=kind), [])
    assert (OBSERVABILITY_NOTE in prompt) is told


RUNNER = {"id": "FR-351", "category": "functional", "priority": "must",
          "title": "Rust runner maps exit code 100 to 1",
          "description": "run-tests.sh exits with 1 when cargo-nextest exits with 100."}
UNOBSERVABLE = {"kind": "unobservable", "requirement_ids": ["FR-351", "FR-52"],
                "summary": "Only the runner script shows it, and no test runs the script.",
                "question": {"question": "How should FR-351 be stated?",
                             "options": ["As the status verification gives a Rust run",
                                         "Drop it"]}}


@pytest.mark.parametrize(("kind", "kept"), [("bugfix", True), ("new_service", False)])
def test_a_criterion_no_test_can_decide_is_asked_about_on_its_own(kind, kept):
    answer = json.dumps({"contradictions": [UNOBSERVABLE, CONTRADICTION]})
    result = parse_contradictions(
        answer, ReviewRoundInput(session_id="requirements-session-1", round=1,
                                 requirements=[RUNNER, FR_52], kind=kind),
        {"FR-1", "FR-52", "FR-351"})
    found = [(item["kind"], item["requirement_ids"]) for item in result.contradictions]
    assert found == ([("unobservable", ["FR-351"])] if kept else []) + [
        ("contradiction", ["FR-1", "FR-52"])]
