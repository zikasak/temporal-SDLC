"""Global skills (FR-282, FR-287, FR-288, FR-290, FR-292, FR-294, NFR-16, TR-17):
GET/POST /skills and PUT/PATCH/DELETE /skills/{skill_id}.

Uploads are multipart form data (a `file` part plus one `workflow_types` field per stage), as
the GlobalSkillUpload schema and the operation descriptions say. Every skill a test creates
has a unique name and is deleted afterwards.
"""
import io
import uuid
import zipfile
from datetime import datetime

import pytest

from conftest import PASSWORD, new_client, sign_in

WORKFLOW_TYPES = ("chat", "requirements", "requirements_review", "api_design", "implementation",
                  "test_generation", "diagnosis", "documentation", "review", "routing")
UNKNOWN_ID = "skill-" + "0" * 32


def unique_name(prefix: str = "ct") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def skill_md(name: str | None, description: str | None, body: str = "Follow these steps.\n") -> bytes:
    lines = ["---"]
    if name is not None:
        lines.append(f"name: {name}")
    if description is not None:
        lines.append(f"description: {description}")
    lines.append("---")
    return ("\n".join(lines) + "\n\n# Skill\n\n" + body).encode()


def zip_of(files: dict, compression=zipfile.ZIP_DEFLATED) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression) as archive:
        for path, content in files.items():
            archive.writestr(path, content)
    return buffer.getvalue()


def md_upload(content: bytes) -> dict:
    return {"file": ("SKILL.md", content, "text/markdown")}


def zip_upload(content: bytes) -> dict:
    return {"file": ("skill.zip", content, "application/zip")}


def form(workflow_types) -> dict:
    return {"workflow_types": list(workflow_types)} if workflow_types is not None else {}


def listed(client) -> list:
    response = client.get("/skills")
    assert response.status_code == 200, response.text
    body = response.json()
    assert isinstance(body, list)
    return body


def listed_names(client) -> set:
    return {skill["name"] for skill in listed(client)}


def find(client, skill_id: str) -> dict | None:
    return next((s for s in listed(client) if s["skill_id"] == skill_id), None)


def parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def assert_detail(response):
    body = response.json()
    assert isinstance(body["detail"], str) and body["detail"], body


def assert_global_skill(skill: dict):
    assert isinstance(skill["skill_id"], str) and skill["skill_id"]
    assert isinstance(skill["name"], str)
    assert isinstance(skill["description"], str)
    assert isinstance(skill["workflow_types"], list)
    assert isinstance(skill["files"], list)
    parse_time(skill["created_at"])
    parse_time(skill["updated_at"])


@pytest.fixture
def created(admin):
    """Uploads skills through POST /skills and deletes the ones still present afterwards."""
    ids = []

    def upload(files: dict, workflow_types=None):
        response = admin.post("/skills", files=files, data=form(workflow_types))
        assert response.status_code == 201, response.text
        skill = response.json()
        ids.append(skill["skill_id"])
        return skill

    yield upload
    for skill_id in ids:
        response = admin.delete(f"/skills/{skill_id}")
        assert response.status_code in (204, 404), response.text


@pytest.fixture(scope="module")
def member(base_url, admin_session):
    """A signed-in account that is not the administrator."""
    login = f"skills-{uuid.uuid4().hex[:12]}"
    with new_client(base_url, admin_session["access_token"]) as admin_client:
        account = admin_client.post("/auth/users", json={"login": login, "password": PASSWORD})
    assert account.status_code == 201, account.text
    session = sign_in(base_url, login, PASSWORD)
    assert session.status_code == 200, session.text
    assert session.json()["admin"] is False
    with new_client(base_url, session.json()["access_token"]) as client:
        yield client


# Sign-in

def test_skill_endpoints_require_sign_in(anonymous):
    upload = md_upload(skill_md(unique_name(), "Anonymous upload."))
    for method, path, kwargs in (
        ("GET", "/skills", {}),
        ("POST", "/skills", {"files": upload}),
        ("PUT", f"/skills/{UNKNOWN_ID}", {"files": upload}),
        ("PATCH", f"/skills/{UNKNOWN_ID}", {"json": {"workflow_types": []}}),
        ("DELETE", f"/skills/{UNKNOWN_ID}", {}),
    ):
        response = anonymous.request(method, path, **kwargs)
        assert response.status_code == 401, (method, path, response.text)


# Upload (FR-282, FR-287)

def test_single_skill_md_upload_creates_a_listed_skill(admin, created):
    name = unique_name()
    skill = created(md_upload(skill_md(name, "Writes release notes.")),
                    ["implementation", "review"])
    assert_global_skill(skill)
    assert skill["name"] == name
    assert skill["description"] == "Writes release notes."
    assert sorted(skill["workflow_types"]) == ["implementation", "review"]
    assert skill["files"] == ["SKILL.md"]

    stored = find(admin, skill["skill_id"])
    assert stored is not None
    assert stored["name"] == name
    assert stored["description"] == "Writes release notes."
    assert sorted(stored["workflow_types"]) == ["implementation", "review"]
    assert stored["files"] == ["SKILL.md"]


def test_zip_upload_keeps_every_file_of_the_skill_folder(admin, created):
    name = unique_name()
    archive = zip_of({
        "SKILL.md": skill_md(name, "Formats the changelog."),
        "reference.md": b"# Reference\n",
        "scripts/format.sh": b"#!/bin/sh\necho formatted\n",
    })
    skill = created(zip_upload(archive), ["documentation"])
    assert skill["name"] == name
    assert skill["description"] == "Formats the changelog."
    assert skill["workflow_types"] == ["documentation"]
    assert sorted(skill["files"]) == ["SKILL.md", "reference.md", "scripts/format.sh"]
    assert sorted(find(admin, skill["skill_id"])["files"]) == \
        ["SKILL.md", "reference.md", "scripts/format.sh"]


def test_upload_without_stages_saves_a_skill_with_no_stages(admin, created):
    skill = created(md_upload(skill_md(unique_name(), "Reaches no agent yet.")))
    assert skill["workflow_types"] == []
    assert find(admin, skill["skill_id"])["workflow_types"] == []


def test_every_settings_workflow_type_is_a_valid_stage(admin, created):
    skill = created(md_upload(skill_md(unique_name(), "Used everywhere.")), WORKFLOW_TYPES)
    assert sorted(skill["workflow_types"]) == sorted(WORKFLOW_TYPES)


def test_skills_are_listed_ordered_by_name(admin, created):
    stem = uuid.uuid4().hex[:10]
    names = [f"ct-{stem}-c", f"ct-{stem}-a", f"ct-{stem}-b"]
    for name in names:
        created(md_upload(skill_md(name, "Ordering check.")))
    ours = [s["name"] for s in listed(admin) if s["name"] in names]
    assert ours == sorted(names)


def test_uploading_a_second_skill_with_the_same_name_conflicts(admin, created):
    name = unique_name()
    first = created(md_upload(skill_md(name, "The first one.")), ["chat"])
    response = admin.post("/skills", files=md_upload(skill_md(name, "The second one.")),
                          data=form(["review"]))
    assert response.status_code == 409, response.text
    assert_detail(response)
    same_name = [s for s in listed(admin) if s["name"] == name]
    assert len(same_name) == 1
    assert same_name[0]["skill_id"] == first["skill_id"]
    assert same_name[0]["description"] == "The first one."
    assert same_name[0]["workflow_types"] == ["chat"]


# Invalid uploads (FR-292, NFR-16)

def invalid_uploads():
    """(id, the name the upload would carry, files, workflow_types) of uploads FR-292 rejects."""
    n = [unique_name("bad") for _ in range(7)]
    return [
        ("zip-without-skill-md", n[0],
         zip_upload(zip_of({"README.md": skill_md(n[0], "No SKILL.md.")})), None),
        ("frontmatter-without-name", n[1], md_upload(skill_md(None, f"Has no name {n[1]}.")), None),
        ("frontmatter-without-description", n[2], md_upload(skill_md(n[2], None)), None),
        ("unreadable-zip", n[3],
         {"file": ("skill.zip", b"PK\x03\x04 not a zip archive " + n[3].encode(),
                   "application/zip")}, None),
        ("path-outside-the-folder", n[4],
         zip_upload(zip_of({"SKILL.md": skill_md(n[4], "Escapes its folder."),
                            "../outside.md": b"outside\n"})), None),
        ("absolute-path", n[5],
         zip_upload(zip_of({"SKILL.md": skill_md(n[5], "Absolute path."),
                            "/etc/outside.md": b"outside\n"})), None),
        ("unknown-workflow-type", n[6], md_upload(skill_md(n[6], "Unknown stage.")),
         ["chat", "no_such_stage"]),
    ]


@pytest.mark.parametrize("case", invalid_uploads(), ids=lambda case: case[0])
def test_invalid_upload_is_rejected_and_nothing_is_saved(admin, case):
    _, name, files, workflow_types = case
    response = admin.post("/skills", files=files, data=form(workflow_types))
    assert response.status_code == 422, response.text
    assert_detail(response)
    assert name not in listed_names(admin)


def test_upload_with_a_colon_in_a_path_is_rejected_at_any_depth(admin):
    # requirement: FR-297
    cases = {
        "top-level": "notes:v2.md",
        "nested": "deploy/notes:v2.md",
    }
    results = {}
    try:
        for label, path in cases.items():
            name = unique_name("colon")
            archive = zip_of({"SKILL.md": skill_md(name, "Holds a colon in a path."),
                              path: b"# Notes v2\n"})
            response = admin.post("/skills", files=zip_upload(archive), data=form(["chat"]))
            results[label] = (name, response)
        for label, (name, response) in results.items():
            assert response.status_code == 422, (label, response.text)
            assert_detail(response)
            assert name not in listed_names(admin), label
    finally:
        for name, response in results.values():
            if response.status_code == 201:
                admin.delete(f"/skills/{response.json()['skill_id']}")


def test_upload_larger_than_5_mb_is_rejected_and_nothing_is_saved(admin):
    name = unique_name("big")
    archive = zip_of({"SKILL.md": skill_md(name, "Too big."),
                      "data.bin": uuid.uuid4().bytes * (360 * 1024)},  # 5.625 MiB, stored
                     compression=zipfile.ZIP_STORED)
    assert len(archive) > 5 * 1024 * 1024
    response = admin.post("/skills", files=zip_upload(archive), data=form(["chat"]))
    assert response.status_code == 413, response.text
    assert_detail(response)
    assert name not in listed_names(admin)


def test_upload_needs_a_file(admin):
    # A multipart/form-data body with only a non-file part: the `file` part is missing.
    response = admin.post("/skills", files={"workflow_types": (None, "chat")})
    assert response.request.headers["content-type"].startswith("multipart/form-data")
    assert response.status_code == 422, response.text
    assert_detail(response)


# Change stages (PATCH, FR-290)

def test_changing_the_stages_replaces_the_selection_and_persists(admin, created):
    skill = created(md_upload(skill_md(unique_name(), "Stage change.")), ["chat"])
    response = admin.patch(f"/skills/{skill['skill_id']}",
                           json={"workflow_types": ["api_design", "diagnosis"]})
    assert response.status_code == 200, response.text
    changed = response.json()
    assert_global_skill(changed)
    assert changed["skill_id"] == skill["skill_id"]
    assert changed["name"] == skill["name"]
    assert sorted(changed["workflow_types"]) == ["api_design", "diagnosis"]
    assert changed["files"] == ["SKILL.md"]
    assert parse_time(changed["updated_at"]) >= parse_time(skill["updated_at"])
    assert sorted(find(admin, skill["skill_id"])["workflow_types"]) == ["api_design", "diagnosis"]


def test_an_empty_stage_list_keeps_the_skill(admin, created):
    skill = created(md_upload(skill_md(unique_name(), "Keep me.")), ["chat", "review"])
    response = admin.patch(f"/skills/{skill['skill_id']}", json={"workflow_types": []})
    assert response.status_code == 200, response.text
    assert response.json()["workflow_types"] == []
    stored = find(admin, skill["skill_id"])
    assert stored is not None
    assert stored["workflow_types"] == []


def test_an_unknown_stage_is_rejected_and_the_selection_kept(admin, created):
    skill = created(md_upload(skill_md(unique_name(), "Unknown stage.")), ["chat"])
    response = admin.patch(f"/skills/{skill['skill_id']}",
                           json={"workflow_types": ["review", "no_such_stage"]})
    assert response.status_code == 422, response.text
    assert_detail(response)
    assert find(admin, skill["skill_id"])["workflow_types"] == ["chat"]


@pytest.mark.parametrize("body", ({}, {"workflow_types": "chat"}, {"workflow_types": None}),
                         ids=("missing", "string", "null"))
def test_stage_change_needs_a_list_of_workflow_types(admin, created, body):
    skill = created(md_upload(skill_md(unique_name(), "Bad stage body.")), ["chat"])
    response = admin.patch(f"/skills/{skill['skill_id']}", json=body)
    assert response.status_code == 422, response.text
    assert_detail(response)
    assert find(admin, skill["skill_id"])["workflow_types"] == ["chat"]


def test_changing_the_stages_of_an_unknown_skill_is_not_found(admin):
    response = admin.patch(f"/skills/{UNKNOWN_ID}", json={"workflow_types": ["chat"]})
    assert response.status_code == 404, response.text
    assert_detail(response)


# Replace (PUT, FR-290)

def test_replacing_a_skill_keeps_its_id_and_replaces_files_and_stages(admin, created):
    name = unique_name()
    skill = created(zip_upload(zip_of({"SKILL.md": skill_md(name, "Version one."),
                                       "old.md": b"old\n"})), ["chat"])
    response = admin.put(f"/skills/{skill['skill_id']}",
                         files=zip_upload(zip_of({"SKILL.md": skill_md(name, "Version two."),
                                                  "new.md": b"new\n"})),
                         data=form(["review"]))
    assert response.status_code == 200, response.text
    replaced = response.json()
    assert_global_skill(replaced)
    assert replaced["skill_id"] == skill["skill_id"]
    assert replaced["name"] == name
    assert replaced["description"] == "Version two."
    assert replaced["workflow_types"] == ["review"]
    assert sorted(replaced["files"]) == ["SKILL.md", "new.md"]
    assert parse_time(replaced["updated_at"]) >= parse_time(skill["updated_at"])

    stored = find(admin, skill["skill_id"])
    assert stored["description"] == "Version two."
    assert sorted(stored["files"]) == ["SKILL.md", "new.md"]
    assert stored["workflow_types"] == ["review"]
    assert [s for s in listed(admin) if s["name"] == name] == [stored]


def test_replacing_with_a_new_name_renames_the_skill(admin, created):
    old_name, new_name = unique_name(), unique_name()
    skill = created(md_upload(skill_md(old_name, "Before rename.")), ["chat"])
    response = admin.put(f"/skills/{skill['skill_id']}",
                         files=md_upload(skill_md(new_name, "After rename.")), data=form(["chat"]))
    assert response.status_code == 200, response.text
    assert response.json()["name"] == new_name
    assert response.json()["skill_id"] == skill["skill_id"]
    names = listed_names(admin)
    assert new_name in names
    assert old_name not in names


def test_replacing_with_the_name_of_another_skill_conflicts_and_saves_nothing(admin, created):
    taken = created(md_upload(skill_md(unique_name(), "Holds the name.")), ["chat"])
    skill = created(md_upload(skill_md(unique_name(), "Stays as it is.")), ["review"])
    response = admin.put(f"/skills/{skill['skill_id']}",
                         files=md_upload(skill_md(taken["name"], "Wants the name.")),
                         data=form(["diagnosis"]))
    assert response.status_code == 409, response.text
    assert_detail(response)
    stored = find(admin, skill["skill_id"])
    assert stored["name"] == skill["name"]
    assert stored["description"] == "Stays as it is."
    assert stored["workflow_types"] == ["review"]
    other = find(admin, taken["skill_id"])
    assert other["description"] == "Holds the name."


def test_invalid_replacement_is_rejected_and_the_skill_kept(admin, created):
    name = unique_name()
    skill = created(md_upload(skill_md(name, "Valid original.")), ["chat"])
    response = admin.put(f"/skills/{skill['skill_id']}",
                         files=md_upload(skill_md(name, None)), data=form(["review"]))
    assert response.status_code == 422, response.text
    assert_detail(response)
    stored = find(admin, skill["skill_id"])
    assert stored["description"] == "Valid original."
    assert stored["workflow_types"] == ["chat"]


def test_oversized_replacement_is_rejected_and_the_skill_kept(admin, created):
    name = unique_name()
    skill = created(md_upload(skill_md(name, "Small original.")), ["chat"])
    archive = zip_of({"SKILL.md": skill_md(name, "Too big."),
                      "data.bin": uuid.uuid4().bytes * (360 * 1024)},
                     compression=zipfile.ZIP_STORED)
    response = admin.put(f"/skills/{skill['skill_id']}", files=zip_upload(archive),
                         data=form(["chat"]))
    assert response.status_code == 413, response.text
    assert_detail(response)
    stored = find(admin, skill["skill_id"])
    assert stored["description"] == "Small original."
    assert stored["files"] == ["SKILL.md"]


def test_replacing_an_unknown_skill_is_not_found(admin):
    name = unique_name()
    response = admin.put(f"/skills/{UNKNOWN_ID}",
                         files=md_upload(skill_md(name, "Nobody to replace.")), data=form(["chat"]))
    assert response.status_code == 404, response.text
    assert_detail(response)
    assert name not in listed_names(admin)


# Delete (FR-290)

def test_deleted_skill_is_no_longer_listed(admin, created):
    skill = created(md_upload(skill_md(unique_name(), "To be deleted.")), ["chat"])
    response = admin.delete(f"/skills/{skill['skill_id']}")
    assert response.status_code == 204, response.text
    assert find(admin, skill["skill_id"]) is None
    assert skill["name"] not in listed_names(admin)
    again = admin.delete(f"/skills/{skill['skill_id']}")
    assert again.status_code == 404, again.text


def test_name_of_a_deleted_skill_can_be_uploaded_again(admin, created):
    name = unique_name()
    first = created(md_upload(skill_md(name, "First life.")))
    assert admin.delete(f"/skills/{first['skill_id']}").status_code == 204
    second = created(md_upload(skill_md(name, "Second life.")))
    assert second["name"] == name
    assert second["description"] == "Second life."


def test_deleting_an_unknown_skill_is_not_found(admin):
    response = admin.delete(f"/skills/{UNKNOWN_ID}")
    assert response.status_code == 404, response.text
    assert_detail(response)


# Other users: read-only (FR-288, FR-294)

def test_other_users_see_the_global_skills_with_their_stages(admin, created, member):
    skill = created(md_upload(skill_md(unique_name(), "Visible to all.")), ["chat", "review"])
    seen = find(member, skill["skill_id"])
    assert seen is not None
    assert seen["name"] == skill["name"]
    assert seen["description"] == "Visible to all."
    assert sorted(seen["workflow_types"]) == ["chat", "review"]


def test_other_users_cannot_upload_a_skill(admin, member):
    name = unique_name()
    response = member.post("/skills", files=md_upload(skill_md(name, "Member upload.")),
                           data=form(["chat"]))
    assert response.status_code == 403, response.text
    assert_detail(response)
    assert name not in listed_names(admin)


def test_other_users_cannot_change_replace_or_delete_a_skill(admin, created, member):
    skill = created(md_upload(skill_md(unique_name(), "Admin owned.")), ["chat"])
    path = f"/skills/{skill['skill_id']}"
    for method, kwargs in (
        ("PATCH", {"json": {"workflow_types": ["review"]}}),
        ("PUT", {"files": md_upload(skill_md(skill["name"], "Member replacement.")),
                 "data": form(["review"])}),
        ("DELETE", {}),
    ):
        response = member.request(method, path, **kwargs)
        assert response.status_code == 403, (method, response.text)
        assert_detail(response)
    stored = find(admin, skill["skill_id"])
    assert stored is not None
    assert stored["description"] == "Admin owned."
    assert stored["workflow_types"] == ["chat"]
