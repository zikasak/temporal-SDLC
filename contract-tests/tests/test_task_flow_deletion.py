"""Deleting a task flow (FR-363, FR-373, FR-375, FR-376) and the `deletable` field of GET /workflows
(FR-368, FR-375): DELETE /workflows/{workflow_id}.

A task flow is started by a requirements session or an onboarding, which need GitHub, Temporal and
an LLM, so the self-contained service holds none. What is checked over HTTP: sign-in, 404 for an ID
that no task flow has (including IDs of other workflow types), that a refused deletion changes
nothing, and, only when Temporal does answer, the `deletable` flag of the listed executions.
Deleting a real task flow (pull request closing, stopping executions, removing documents and
requirements, the failure bodies) needs the real dependencies and is not tested."""
import uuid

import pytest


def unknown(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex}"


def test_deleting_a_task_flow_requires_sign_in(anonymous):
    response = anonymous.delete(f"/workflows/{unknown('task')}")
    assert response.status_code == 401, response.text
    assert response.headers["www-authenticate"] == "Bearer"


@pytest.mark.parametrize("prefix", (
    "task",
    "requirements-session",
    "onboarding",
    "delivery",
    "llm",
), ids=("task-like", "requirements-session", "onboarding", "delivery", "chat"))
def test_deleting_an_id_that_is_no_task_flow_is_not_found(admin, prefix):
    # The contract: 404 when no task flow has this workflow_id, including any other workflow type.
    # Whether an ID exists is only known through Temporal: 503 when it cannot be reached.
    response = admin.delete(f"/workflows/{unknown(prefix)}")
    assert response.status_code in (404, 503), response.text
    assert response.json()["detail"]
    if admin.get("/workflows").status_code == 200:
        # Temporal answers, so the lookup must report the missing task flow.
        again = admin.delete(f"/workflows/{unknown(prefix)}")
        assert again.status_code == 404, again.text
        assert again.json()["detail"]


def test_a_refused_deletion_leaves_the_listing_unchanged(admin):
    def workflow_ids():
        response = admin.get("/workflows", params={"type": "TaskWorkflow"})
        assert response.status_code in (200, 503), response.text
        if response.status_code == 503:
            return None
        return sorted(item["workflow_id"] for item in response.json()["workflows"])

    before = workflow_ids()
    refused = admin.delete(f"/workflows/{unknown('task')}")
    assert refused.status_code in (404, 503), refused.text
    assert refused.json()["detail"]
    assert workflow_ids() == before


def test_task_flows_say_whether_the_user_may_delete_them(admin):
    response = admin.get("/workflows")
    assert response.status_code in (200, 503), response.text
    if response.status_code == 503:
        assert response.json()["detail"]
        return
    for item in response.json()["workflows"]:
        assert "deletable" in item, item
        if item["workflow_type"] == "TaskWorkflow":
            # The administrator may delete every task flow.
            assert item["deletable"] is True, item
        else:
            assert item["deletable"] is None, item
