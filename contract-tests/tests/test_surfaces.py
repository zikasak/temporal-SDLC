"""Surfaces and runner approvals (FR-338, FR-339, FR-346, FR-350, TR-32, NFR-26):
GET /surfaces and PUT /surfaces/{owner}/{repo}/{surface}/digests/{digest}/decision.

Surfaces are recorded by onboardings and deliveries, which need GitHub, Temporal and an LLM, so
the self-contained service has none. What is checked over HTTP: sign-in, read access for every
signed-in user, filter validation and filtering, administrator-only decisions, input validation
and 404 for unknown repositories, surfaces and digests. Shape and ordering rules are verified on
whatever digests the service holds, so they are meaningful only against a service that has some.
Approving or rejecting a real digest would change shared state and is not attempted.
"""
import hashlib
import uuid
from datetime import datetime

import pytest

from conftest import PASSWORD, new_client, sign_in

STATUSES = ("pending", "approved", "rejected")
KINDS_SOURCES = ("base_branch", "delivery_branch")
REQUIRED = ("repository", "surface", "kind", "digest", "status", "current", "source",
            "branch", "seen_at")


def unknown_repo() -> str:
    return f"ct-{uuid.uuid4().hex[:12]}/ct-{uuid.uuid4().hex[:12]}"


def digest() -> str:
    return hashlib.sha256(uuid.uuid4().bytes).hexdigest()


def decision_path(repository: str, surface: str = "web", value: str | None = None) -> str:
    return f"/surfaces/{repository}/{surface}/digests/{value or digest()}/decision"


def parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


@pytest.fixture(scope="module")
def member(base_url, admin_session):
    """A signed-in account that is not the administrator."""
    login = f"surfaces-{uuid.uuid4().hex[:12]}"
    with new_client(base_url, admin_session["access_token"]) as admin_client:
        account = admin_client.post("/auth/users", json={"login": login, "password": PASSWORD})
    assert account.status_code == 201, account.text
    session = sign_in(base_url, login, PASSWORD)
    assert session.status_code == 200, session.text
    assert session.json()["admin"] is False
    with new_client(base_url, session.json()["access_token"]) as client:
        yield client


def listed(client, **params) -> list:
    response = client.get("/surfaces", params=params)
    assert response.status_code == 200, response.text
    body = response.json()
    assert isinstance(body, list)
    return body


# Sign-in

def test_surface_endpoints_require_sign_in(anonymous):
    assert anonymous.get("/surfaces").status_code == 401
    response = anonymous.put(decision_path("octo/app"), json={"decision": "approve"})
    assert response.status_code == 401, response.text


# Listing (FR-346, FR-350)

def test_listing_is_open_to_every_signed_in_user_and_the_same_for_all(admin, member):
    as_admin = listed(admin)
    as_member = listed(member)
    key = lambda item: (item["repository"], item["surface"], item["digest"])  # noqa: E731
    assert sorted(map(key, as_admin)) == sorted(map(key, as_member))


def test_listed_digests_have_the_documented_shape_and_newest_first_order(admin):
    items = listed(admin)
    by_repository: dict[str, list[datetime]] = {}
    for item in items:
        for field in REQUIRED:
            assert item.get(field) is not None, (field, item)
        assert item["status"] in STATUSES
        assert item["source"] in KINDS_SOURCES
        assert isinstance(item["current"], bool)
        assert len(item["digest"]) == 64
        int(item["digest"], 16)
        by_repository.setdefault(item["repository"], []).append(parse_time(item["seen_at"]))
        if item["status"] == "pending":
            assert item.get("decided_by") is None
        else:
            assert item.get("decided_by"), item
            parse_time(item["decided_at"])
        if item["status"] != "rejected":
            assert item.get("rejection_notice") is None
    for times in by_repository.values():
        assert times == sorted(times, reverse=True)


@pytest.mark.parametrize("repository", ("noslash", "a/b/c", "/name", "owner/", "has space/x"))
def test_repository_filter_must_be_owner_and_name(admin, repository):
    response = admin.get("/surfaces", params={"repository": repository})
    assert response.status_code == 422, response.text
    assert response.json().get("detail")


@pytest.mark.parametrize("status", ("done", "accepted", "approve"))
def test_status_filter_must_be_a_known_status(admin, status):
    response = admin.get("/surfaces", params={"status": status})
    assert response.status_code == 422, response.text
    assert response.json().get("detail")


def test_repository_filter_returns_only_that_repository(admin):
    assert listed(admin, repository=unknown_repo()) == []
    items = listed(admin)
    if items:
        wanted = items[0]["repository"]
        # Compared case-insensitively.
        filtered = listed(admin, repository=wanted.swapcase())
        assert filtered
        assert {i["repository"].lower() for i in filtered} == {wanted.lower()}
        assert len(filtered) == len([i for i in items if i["repository"].lower() == wanted.lower()])


@pytest.mark.parametrize("status", STATUSES)
def test_status_filter_returns_only_that_status(admin, status):
    items = listed(admin, status=status)
    assert all(item["status"] == status for item in items)
    everything = listed(admin)
    assert len(items) == len([i for i in everything if i["status"] == status])


# Decisions (FR-338, FR-350)

@pytest.mark.parametrize("decision", ("approve", "reject"))
def test_other_users_cannot_decide(member, decision):
    response = member.put(decision_path(unknown_repo()), json={"decision": decision})
    assert response.status_code == 403, response.text
    assert response.json().get("detail")


@pytest.mark.parametrize("decision", ("approve", "reject"))
def test_decision_on_an_unknown_repository_is_not_found(admin, decision):
    response = admin.put(decision_path(unknown_repo()), json={"decision": decision})
    assert response.status_code == 404, response.text
    assert response.json().get("detail")


@pytest.mark.parametrize("body", (
    {}, {"decision": "maybe"}, {"decision": "approved"}, {"decision": "APPROVE"},
    {"decision": None}, {"decision": 1}, {"decision": ["approve"]}, ["approve"], "approve",
), ids=repr)
def test_decision_body_must_hold_approve_or_reject(admin, body):
    # The contract does not say whether the repository lookup (404) or the body
    # validation (422) comes first, so either rejection is accepted.
    response = admin.put(decision_path(unknown_repo()), json=body)
    assert response.status_code in (404, 422), response.text
    assert response.json().get("detail")


def test_decision_without_a_body_is_rejected(admin):
    response = admin.put(decision_path(unknown_repo()))
    assert response.status_code in (404, 422), response.text
    assert response.json().get("detail")


def test_a_digest_that_is_not_64_hex_digits_is_not_accepted(admin):
    for value in ("abc123", "z" * 64, "a" * 63):
        response = admin.put(decision_path(unknown_repo(), value=value),
                             json={"decision": "approve"})
        assert response.status_code in (404, 422), (value, response.text)
        assert response.json().get("detail")


def test_failed_decisions_leave_the_listing_unchanged(admin):
    before = listed(admin)
    admin.put(decision_path(unknown_repo()), json={"decision": "reject"})
    admin.put(decision_path(unknown_repo()), json={"decision": "nonsense"})
    assert listed(admin) == before
