"""Mentions (FR-302, FR-303, NFR-18): GET /mentions/{session_id}, its /file and
/skills/{name}.

The service runs without Temporal or GitHub, so no session of it has a repository checkout:
what a checkout lists is left to the backend's own tests, and these check how the API
answers without one, and that a chat reads the global skills selected for Chat.
"""
import uuid

import pytest

REQUIREMENTS = "requirements-session-" + uuid.uuid4().hex
CHAT = "llm-request-" + uuid.uuid4().hex


def skill_md(name: str, description: str) -> bytes:
    return f"---\nname: {name}\ndescription: {description}\n---\n\n# Skill\n\nSteps.\n".encode()


def test_mentions_require_sign_in(anonymous):
    for path in (f"/mentions/{REQUIREMENTS}", f"/mentions/{REQUIREMENTS}/file?path=README.md",
                 f"/mentions/{CHAT}/skills/anything"):
        response = anonymous.get(path)
        assert response.status_code == 401, (path, response.text)


@pytest.mark.parametrize("session_id", [
    "requirements-session-" + uuid.uuid4().hex,
    "onboarding-session-" + uuid.uuid4().hex,
    "architecture-session-" + uuid.uuid4().hex,
    "api-design-session-" + uuid.uuid4().hex,
    "llm-request-" + uuid.uuid4().hex,
])
def test_a_session_without_a_checkout_is_not_ready(admin, session_id):
    for path in (f"/mentions/{session_id}", f"/mentions/{session_id}/file?path=README.md"):
        response = admin.get(path)
        assert response.status_code == 409, (path, response.text)
        assert response.json()["detail"] == "The repository is not checked out yet"


@pytest.mark.parametrize("session_id", [
    "fix-session-" + uuid.uuid4().hex,
    "requirements-session-short",
    "requirements-session-" + "G" * 32,
])
def test_an_id_of_no_session_with_mentions_is_not_found(admin, session_id):
    response = admin.get(f"/mentions/{session_id}")
    assert response.status_code == 404, response.text


def test_the_file_viewer_needs_a_path(admin):
    response = admin.get(f"/mentions/{REQUIREMENTS}/file")
    assert response.status_code == 422, response.text


def test_a_chat_reads_the_global_skills_selected_for_it(admin):
    selected, other = (f"ct-mention-{uuid.uuid4().hex[:12]}" for _ in range(2))
    ids = []
    try:
        for name, stage in ((selected, "chat"), (other, "requirements")):
            response = admin.post(
                "/skills", data={"workflow_types": [stage]},
                files={"file": ("SKILL.md", skill_md(name, f"Skill {name}."), "text/markdown")})
            assert response.status_code == 201, response.text
            ids.append(response.json()["skill_id"])
        found = admin.get(f"/mentions/{CHAT}/skills/{selected}")
        assert found.status_code == 200, found.text
        body = found.json()
        assert body["name"] == selected and body["source"] == "global"
        assert body["description"] == f"Skill {selected}."
        assert "# Skill" in body["content"] and body["files"] == ["SKILL.md"]
        # Selected for another stage: not one the chat's model gets.
        assert admin.get(f"/mentions/{CHAT}/skills/{other}").status_code == 404
    finally:
        for skill_id in ids:
            admin.delete(f"/skills/{skill_id}")
