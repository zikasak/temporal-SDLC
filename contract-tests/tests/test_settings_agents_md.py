"""The AGENTS.md size limit `agent.agents_md_chars` of GET/PUT /settings (FR-291, NFR-17).

How AGENTS.md reaches the system message is internal to the agents; over HTTP the setting
itself is observable. Saves re-send the workflow settings the service returned, so they may
answer 503 when a provider's models cannot be listed (documented); the persistence checks then
have nothing to observe, and the 503 must carry a detail.
"""
import pytest


def get_settings(client) -> dict:
    response = client.get("/settings")
    assert response.status_code == 200, response.text
    return response.json()


def save(client, body: dict):
    response = client.put("/settings", json=body)
    assert response.status_code in (200, 503), response.text
    if response.status_code == 503:
        assert isinstance(response.json()["detail"], str) and response.json()["detail"]
    return response


def test_settings_show_a_non_negative_agents_md_limit(admin):
    agent = get_settings(admin)["agent"]
    assert isinstance(agent["agents_md_chars"], int)
    assert not isinstance(agent["agents_md_chars"], bool)
    assert agent["agents_md_chars"] >= 0


@pytest.mark.parametrize("value", (-1, -32000, "many", 1.5),
                         ids=("minus-one", "large-negative", "string", "fraction"))
def test_invalid_agents_md_limit_is_rejected_and_nothing_is_saved(admin, value):
    before = get_settings(admin)
    agent = {"contract_embed_chars": before["agent"]["contract_embed_chars"],
             "agents_md_chars": value}
    response = admin.put("/settings", json={"workflows": before["workflows"], "agent": agent})
    assert response.status_code == 422, response.text
    assert response.json()["detail"]
    after = get_settings(admin)
    assert after["agent"] == before["agent"]
    assert after["workflows"] == before["workflows"]


def test_agents_md_limit_is_saved_kept_when_omitted_and_zero_is_allowed(admin):
    before = get_settings(admin)
    embed = before["agent"]["contract_embed_chars"]
    original = before["agent"]["agents_md_chars"]
    target = 12345 if original != 12345 else 23456
    try:
        saved = save(admin, {"workflows": before["workflows"],
                             "agent": {"contract_embed_chars": embed, "agents_md_chars": target}})
        if saved.status_code == 503:
            return
        assert saved.json()["agent"]["agents_md_chars"] == target
        assert get_settings(admin)["agent"]["agents_md_chars"] == target

        # Omitted inside agent: the saved limit stays.
        kept = save(admin, {"workflows": before["workflows"],
                            "agent": {"contract_embed_chars": embed}})
        assert kept.status_code == 200, kept.text
        assert get_settings(admin)["agent"]["agents_md_chars"] == target

        # Omitted agent section: the agent settings stay.
        kept = save(admin, {"workflows": before["workflows"]})
        assert kept.status_code == 200, kept.text
        assert get_settings(admin)["agent"] == {**before["agent"], "agents_md_chars": target}

        # 0 means unlimited and is a valid value.
        unlimited = save(admin, {"workflows": before["workflows"],
                                 "agent": {"contract_embed_chars": embed, "agents_md_chars": 0}})
        assert unlimited.status_code == 200, unlimited.text
        assert get_settings(admin)["agent"]["agents_md_chars"] == 0
    finally:
        restore = admin.put("/settings", json={
            "workflows": before["workflows"],
            "agent": {"contract_embed_chars": embed, "agents_md_chars": original}})
        assert restore.status_code in (200, 503), restore.text
