from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any, Literal, NotRequired, TypedDict

from app.conversations.models import ConversationMessage, ForkOrigin
from app.github.models import RepositoryCheckout, RepositorySelection
from app.requirements_review.models import RequirementsReview

Category = Literal["functional", "non_functional", "technical"]
Priority = Literal["must", "should", "could"]
# A session is `preparing` while its repository is checked out, before any model turn.
SessionStatus = Literal["preparing", "interviewing", "turn_running", "finalizing", "completed",
                        "failed"]

CATEGORY_PREFIXES: dict[str, str] = {
    "functional": "FR",
    "non_functional": "NFR",
    "technical": "TR",
}
PRIORITIES = ("must", "should", "could")
KIND_PROBLEM = ("The kind of task is not set yet; record it in the interview, or choose it "
                "with the selector in the session panel, before finalizing.")

# What the session's task is. Only the user can say which; it is never inferred.
TaskKind = Literal["new_service", "api_change", "bugfix", "maintenance", "docs"]
TASK_KINDS: dict[str, str] = {
    "new_service": "a new service built from nothing",
    "api_change": "a change to an existing service's API, such as a new endpoint or a "
                  "changed field",
    "bugfix": "a bugfix or another change to an existing service's behaviour that leaves "
              "its API as it is, proved by tests that fail before the change",
    "maintenance": "a change to an existing repository that leaves the service's API and "
                   "behaviour as they are, such as to its own tests, a refactoring, its CI "
                   "or build, or a dependency upgrade: nothing a new test could see fail "
                   "before the change",
    "docs": "a change to documentation only",
}
# What a maintenance task concerns, as the user says it in the interview: the code (a
# refactoring, its CI, build or dependencies), the repository's own tests, or both. The
# code is the implementation's author's, the tests the unit tests' author's.
MaintenanceConcerns = Literal["code", "tests", "both"]
MAINTENANCE_CONCERNS: dict[str, str] = {
    "code": ("the code, its CI, build or dependencies; the repository's own tests change "
             "only where the code change breaks them"),
    "tests": "only the repository's own unit and integration tests",
    "both": "the code and the repository's own tests",
}
CONCERNS_PROBLEM = ("A maintenance task has to say whether it concerns the code, the "
                    "repository's own tests or both; record it in the interview before "
                    "finalizing.")
# Kinds that change the service a repository was published with: their requirements
# join its contract, and may end requirements of it.
CHANGE_KINDS = ("api_change", "bugfix")
# Kinds that work on a repository this pipeline published, and so start from the
# contract it holds.
CONTRACT_KINDS = (*CHANGE_KINDS, "maintenance", "docs")
# Those of them that leave the API as it is and are delivered straight from the interview.
DIRECT_KINDS = ("bugfix", "maintenance", "docs")


class Requirement(TypedDict):
    id: str
    category: Category
    title: str
    description: str
    priority: Priority
    rationale: NotRequired[str]
    # The architecture component the requirement is grouped under; None (or absent) while
    # it has none, such as while the task's flow has no architecture components.
    component: NotRequired[str | None]


@dataclass
class RequirementsState:
    """Workflow input and query result; carried over by continue-as-new."""

    messages: list[ConversationMessage] = field(default_factory=list)
    requirements: list[Requirement] = field(default_factory=list)
    # Unset until the user has said what kind of task this is.
    kind: TaskKind | None = None
    # What a maintenance task concerns; unset until the user has said it.
    concerns: MaintenanceConcerns | None = None
    # Requirements of the repository's contract that a change to its service ends: they
    # leave the contract when the change is published.
    retired: list[Requirement] = field(default_factory=list)
    status: SessionStatus = "interviewing"
    document: dict[str, Any] | None = None
    error: str | None = None
    forked_from: ForkOrigin | None = None
    repository: RepositorySelection | None = None
    # Set once the repository is on the worker's disk; forks check out their own.
    checkout: RepositoryCheckout | None = None
    # The contract the repository was published with, read when a task on an existing
    # service is finalized. The delivery of a task that leaves the API as it is starts
    # from it here; the API design of any other starts from it.
    contract: dict[str, Any] | None = None
    # The commit of the checkout that contract was read from.
    contract_commit: str | None = None
    # The API design such a session started itself before the architecture stage existed;
    # no longer reported.
    api_design_session_id: str | None = None
    # The architecture session the session started itself once the user finalized a new
    # service or an API change; it hands the task on to the API design, which is a child
    # of this session too, as are forks of either. In a task flow, the task flow starts it
    # once the user finalized a new service or an API change.
    architecture_session_id: str | None = None
    # The top-level task flow (TaskWorkflow) the session is a stage of; None for sessions
    # started before task flows, which start their next stages themselves.
    task_flow_id: str | None = None
    # The architecture session the task flow reserved for the task.
    next_session_id: str | None = None
    # The task flow's requirements review (RequirementsReviewWorkflow) of this session, and
    # its state; None for sessions started before the review, which is then never run.
    review_id: str | None = None
    review: RequirementsReview = field(default_factory=RequirementsReview)


def numbered_after(requirements: list[Requirement], published: Iterable[str],
                   ) -> list[Requirement]:
    """The requirements of a change to a service, with a new ID for each one whose ID a
    requirement of the service's contract (`published`) already has. Applying it again
    changes nothing."""
    taken = set(published)
    result = []
    for item in requirements:
        if item["id"] in taken:
            prefix = CATEGORY_PREFIXES[item["category"]] + "-"
            numbers = [int(used[len(prefix):]) for used in taken
                       if used.startswith(prefix) and used[len(prefix):].isdigit()]
            item = {**item, "id": f"{prefix}{max(numbers, default=0) + 1}"}
        taken.add(item["id"])
        result.append(item)
    return result
