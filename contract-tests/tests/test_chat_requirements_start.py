"""Starting a requirements interview from a chat (FR-311 to FR-320, TR-25):
POST /llm/requests/{id}/requirements-preparations, POST .../requirements-sessions and the
llm-preparation- IDs of GET .../ and POST .../retry.

A chat conversation needs Temporal and an LLM, and a chat's repository needs GitHub, so the
self-contained service can't hold a chat branch. These tests cover what the API answers
without one: sign-in, the body of the confirmed preview and its bounds, and unknown IDs.
Invalid bodies are sent to unknown requests, as the suite does for other endpoints, so they
are only rejected if validation comes before the lookup.
"""
import uuid

import pytest

KINDS = ("new_service", "api_change", "bugfix", "maintenance", "docs")
CATEGORIES = ("functional", "non_functional", "technical")
PRIORITIES = ("must", "should", "could")


def request_id() -> str:
    return "llm-request-" + uuid.uuid4().hex


def preparation_id() -> str:
    return "llm-preparation-" + uuid.uuid4().hex


def requirement(**changes) -> dict:
    return {"title": "Export a report", "description": "The user can export the report as CSV.",
            "category": "functional", "priority": "must", **changes}


def preview(**changes) -> dict:
    return {"task": "Add a CSV export to the report page.", "kind": "api_change",
            "requirements": [requirement()], **changes}


def test_chat_requirements_endpoints_require_sign_in(anonymous):
    rid, pid = request_id(), preparation_id()
    calls = (
        ("POST", f"/llm/requests/{rid}/requirements-preparations", None),
        ("POST", f"/llm/requests/{rid}/requirements-sessions", preview()),
        ("GET", f"/llm/requests/{pid}", None),
        ("POST", f"/llm/requests/{pid}/retry", None),
    )
    for method, path, body in calls:
        response = anonymous.request(method, path, json=body)
        assert response.status_code == 401, path
        assert response.headers["www-authenticate"] == "Bearer", path


def test_preparing_from_an_unknown_request_is_not_found(admin):
    response = admin.post(f"/llm/requests/{request_id()}/requirements-preparations")
    assert response.status_code == 404, response.text
    assert response.json()["detail"]


def test_an_unknown_preparation_request_is_not_found(admin):
    pid = preparation_id()
    assert admin.get(f"/llm/requests/{pid}").status_code == 404
    response = admin.post(f"/llm/requests/{pid}/retry")
    assert response.status_code == 404, response.text
    assert response.json()["detail"]


@pytest.mark.parametrize("new_id", (request_id, preparation_id), ids=("request", "preparation"))
def test_starting_a_session_from_an_unknown_request_is_not_found(admin, new_id):
    response = admin.post(f"/llm/requests/{new_id()}/requirements-sessions", json=preview())
    assert response.status_code == 404, response.text
    assert response.json()["detail"]


@pytest.mark.parametrize("kind", KINDS)
def test_every_documented_kind_passes_validation(admin, kind):
    # Valid up to the lookup: an unknown request is the only thing left to refuse.
    response = admin.post(f"/llm/requests/{request_id()}/requirements-sessions",
                          json=preview(kind=kind))
    assert response.status_code == 404, response.text


def test_the_preview_may_hold_no_requirements_and_every_category_and_priority(admin):
    path = f"/llm/requests/{request_id()}/requirements-sessions"
    assert admin.post(path, json=preview(requirements=[])).status_code == 404
    every = [requirement(category=category, priority=priority)
             for category in CATEGORIES for priority in PRIORITIES]
    assert admin.post(path, json=preview(requirements=every)).status_code == 404


def test_preview_bounds_are_inclusive(admin):
    # 10000-character task, 300-character title, 200 requirements: all still valid.
    body = preview(task="t" * 10000, requirements=[
        requirement(title="x" * 300, description="d" * 1000) for _ in range(200)])
    response = admin.post(f"/llm/requests/{request_id()}/requirements-sessions", json=body)
    assert response.status_code == 404, response.text


@pytest.mark.parametrize("body", (
    {"kind": "docs", "requirements": []},
    {"task": "Do it.", "requirements": []},
    {"task": "Do it.", "kind": "docs"},
    preview(task=""),
    preview(task="   "),
    preview(kind="refactoring"),
    preview(kind=None),
    preview(requirements=None),
    preview(requirements="all"),
    preview(requirements=[requirement()] * 201),
    preview(requirements=[{"description": "No title.", "category": "functional",
                           "priority": "must"}]),
    preview(requirements=[{"title": "No description.", "category": "functional",
                           "priority": "must"}]),
    preview(requirements=[{"title": "No category.", "description": "d", "priority": "must"}]),
    preview(requirements=[{"title": "No priority.", "description": "d",
                           "category": "functional"}]),
    preview(requirements=[requirement(title="   ")]),
    preview(requirements=[requirement(title="x" * 301)]),
    preview(requirements=[requirement(description="")]),
    preview(requirements=[requirement(description="d" * 10001)]),
    preview(requirements=[requirement(category="business")]),
    preview(requirements=[requirement(priority="never")]),
), ids=("no-task", "no-kind", "no-requirements", "empty-task", "blank-task", "unknown-kind",
        "null-kind", "null-requirements", "requirements-string", "201-requirements",
        "requirement-without-title", "requirement-without-description",
        "requirement-without-category", "requirement-without-priority", "blank-title",
        "title-301", "empty-description", "description-10001", "unknown-category",
        "unknown-priority"))
def test_an_invalid_preview_is_rejected(admin, body):
    response = admin.post(f"/llm/requests/{request_id()}/requirements-sessions", json=body)
    assert response.status_code in (413, 422), response.text
    assert response.json()["detail"]


def test_a_task_over_10000_characters_is_rejected(admin):
    response = admin.post(f"/llm/requests/{request_id()}/requirements-sessions",
                          json=preview(task="t" * 10001))
    assert response.status_code in (413, 422), response.text
    assert response.json()["detail"]
