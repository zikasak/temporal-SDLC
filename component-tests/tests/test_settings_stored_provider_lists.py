"""The settings routes serve the provider lists stored in the database.

Seam: app.api.routes.settings (read_settings, read_providers, update_settings).
Faked collaborators: the PROVIDERS entries and get_provider_options (live discovery),
app.settings.storage, app.settings.endpoint (get_stored_endpoint, resolve), the build
cache and the administrator lookup. The routes' own helpers run as they are.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from fastapi import HTTPException

import app.settings.providers as providers
from app.api.routes.settings import read_providers, read_settings, update_settings
from app.settings.endpoint import OpenAIEndpoint
from app.settings.models import ModelSettings
from app.settings.providers import ProviderOptions

from settings_fakes import (
    ADMIN, FakeStore, LABELS, failing, fixed, install_discovery, install_storage, instant,
    model, options_dict, plain, put_body, replace_everywhere, stored_entry, workflow_settings,
)

PI_AT = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
CLAUDE_AT = datetime(2026, 12, 1, 10, 30, tzinfo=timezone.utc)

PI_STORED = [model("pi-stored-a", ["default", "high"], 200000), model("pi-stored-b", ["default"])]
CLAUDE_STORED = [model("claude-stored", ["default"])]

PI_FRESH = [model("pi-fresh", ["default", "high"])]
CLAUDE_FRESH = [model("claude-fresh", ["default"])]


def ids(provider: dict[str, Any]) -> list[str]:
    return [item["id"] for item in provider["models"]]


def stored_lists() -> dict[str, dict[str, Any]]:
    return {"pi": stored_entry("pi", PI_STORED, PI_AT),
            "claude": stored_entry("claude", CLAUDE_STORED, CLAUDE_AT)}


class TestReadSettingsFromTheDatabase:
    async def test_the_provider_lists_are_the_stored_lists_with_their_discovery_time(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        # requirement: FR-307
        install_storage(monkeypatch, FakeStore(stored_lists()))
        calls = install_discovery(monkeypatch, {})

        view = plain(await read_settings(user=ADMIN))

        pi, claude = view["providers"]["pi"], view["providers"]["claude"]
        assert ids(pi) == ["pi-stored-a", "pi-stored-b"]
        assert ids(claude) == ["claude-stored"]
        assert pi["label"] == "Pi"
        assert instant(pi["discovered_at"]) == PI_AT
        assert instant(claude["discovered_at"]) == CLAUDE_AT
        assert calls == [], f"GET /settings discovered the providers {calls}"
        assert "openai" not in view["providers"], "openai is offered only with a saved endpoint"

    async def test_an_adapter_with_no_stored_list_has_no_models_no_error_and_no_time(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        # requirement: FR-307
        install_storage(monkeypatch, FakeStore({"pi": stored_entry("pi", PI_STORED, PI_AT)}))
        calls = install_discovery(monkeypatch, {})

        view = plain(await read_settings(user=ADMIN))

        claude = view["providers"]["claude"]
        assert claude["models"] == []
        assert claude["error"] is None
        assert claude["discovered_at"] is None
        assert ids(view["providers"]["pi"]) == ["pi-stored-a", "pi-stored-b"]
        assert calls == []

    async def test_openai_is_offered_with_no_list_while_an_endpoint_is_saved(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        # requirement: FR-307
        endpoint = OpenAIEndpoint(base_url="https://llm.example.com/v1", api_key="k",
                                  display_name="Company LLM")
        install_storage(monkeypatch, FakeStore(stored_lists()), endpoint)
        calls = install_discovery(monkeypatch, {})

        view = plain(await read_settings(user=ADMIN))

        openai = view["providers"]["openai"]
        assert openai["models"] == [] and openai["discovered_at"] is None
        assert calls == []


class TestReadSettingsDoesNotWaitForDiscovery:
    async def test_it_answers_at_once_while_every_provider_hangs(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        # requirement: NFR-19
        install_storage(monkeypatch, FakeStore(stored_lists()))
        released = asyncio.Event()

        async def hang(*args: object, **kwargs: object) -> list:  # type: ignore[type-arg]
            await released.wait()
            return []

        calls = install_discovery(monkeypatch, {name: hang for name in LABELS})

        try:
            view = plain(await asyncio.wait_for(read_settings(user=ADMIN), timeout=5))
        except asyncio.TimeoutError:
            pytest.fail("GET /settings waited for a provider's discovery instead of "
                        "answering from the database")
        finally:
            released.set()

        assert ids(view["providers"]["pi"]) == ["pi-stored-a", "pi-stored-b"]
        assert ids(view["providers"]["claude"]) == ["claude-stored"]
        assert calls == []
        assert view["workflows"]["chat"]["model"] == "old-model", (
            "the stored workflow settings are returned")

    async def test_it_answers_with_the_stored_lists_while_every_provider_fails(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        # requirement: NFR-19
        install_storage(monkeypatch, FakeStore(stored_lists()))
        calls = install_discovery(
            monkeypatch, {name: failing(f"{name} is down") for name in LABELS})

        view = plain(await asyncio.wait_for(read_settings(user=ADMIN), timeout=5))

        assert ids(view["providers"]["pi"]) == ["pi-stored-a", "pi-stored-b"]
        assert view["providers"]["pi"]["error"] is None
        assert calls == []


class TestReadProvidersRefreshesAtOnce:
    async def test_it_discovers_even_when_a_recent_list_is_stored_and_stores_and_returns_the_results(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        # requirement: FR-310
        recent = datetime.now(timezone.utc) - timedelta(minutes=1)
        store = FakeStore({"pi": stored_entry("pi", PI_STORED, recent)})
        install_storage(monkeypatch, store)
        calls = install_discovery(monkeypatch, {"pi": fixed(PI_FRESH),
                                                "claude": fixed(CLAUDE_FRESH)})

        before = datetime.now(timezone.utc)
        result = plain(await read_providers())

        assert sorted(calls) == ["claude", "pi"], f"discovered {calls}"
        assert ids(result["pi"]) == ["pi-fresh"]
        assert ids(result["claude"]) == ["claude-fresh"]
        saved = {adapter: (options, at) for adapter, options, at in store.saved_lists}
        assert sorted(saved) == ["claude", "pi"]
        assert saved["pi"][0]["models"] == [item.model_dump() for item in PI_FRESH]
        assert saved["claude"][0]["models"] == [item.model_dump() for item in CLAUDE_FRESH]
        for adapter, (_, at) in saved.items():
            assert at.tzinfo is not None and at >= before - timedelta(seconds=1), (
                f"the saved time of {adapter} is not the time of this discovery: {at!r}")

    async def test_the_saved_openai_endpoint_is_given_to_its_discovery(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        # requirement: FR-310
        endpoint = OpenAIEndpoint(base_url="https://llm.example.com/v1", api_key="secret-key",
                                  display_name="Company LLM")
        store = FakeStore()
        install_storage(monkeypatch, store, endpoint)
        received: list[tuple[Any, ...]] = []

        async def openai(*args: Any, **kwargs: Any) -> list:  # type: ignore[type-arg]
            received.append((*args, *kwargs.values()))
            return [model("gpt-company")]

        calls = install_discovery(monkeypatch, {"pi": fixed(PI_FRESH),
                                                "claude": fixed(CLAUDE_FRESH),
                                                "openai": openai})

        result = plain(await read_providers())

        assert "openai" in calls
        assert received and endpoint in received[0], (
            f"the openai discovery was not given the saved endpoint: {received}")
        assert ids(result["openai"]) == ["gpt-company"]
        assert "openai" in [adapter for adapter, _, _ in store.saved_lists]

    async def test_a_failed_provider_keeps_its_stored_list_with_the_error(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        # requirement: FR-309
        store = FakeStore(stored_lists())
        install_storage(monkeypatch, store)
        install_discovery(monkeypatch, {"pi": failing("pi is unreachable"),
                                        "claude": fixed(CLAUDE_FRESH)})

        result = plain(await read_providers())

        assert ids(result["pi"]) == ["pi-stored-a", "pi-stored-b"]
        assert result["pi"]["error"], "the failure is reported as the provider's error"
        assert [adapter for adapter, _, _ in store.saved_lists] == ["claude"]
        assert store.stored["pi"]["options"] == options_dict("pi", PI_STORED)


async def put_outcome(body: Any) -> tuple[int, Any]:
    """The status and detail (or result) of a PUT /settings."""
    try:
        result = await update_settings(body=body, user=ADMIN)
    except HTTPException as exc:
        return exc.status_code, exc.detail
    return getattr(result, "status_code", 200), result


def install_live(monkeypatch: pytest.MonkeyPatch, live: dict[str, ProviderOptions],
                 queried: list[Any]) -> None:
    """Observe the live discovery PUT /settings checks against: the real
    get_provider_options runs over the faked PROVIDERS entries (installed with
    install_discovery) and every call of it is recorded in `queried`. `live` documents what
    those entries answer."""
    real = providers.get_provider_options

    async def get_provider_options(adapters: Any = None, *,
                                   endpoint: Any = None) -> dict[str, ProviderOptions]:
        queried.append(list(adapters) if adapters is not None else None)
        return await real(adapters, endpoint=endpoint)

    replace_everywhere(monkeypatch, providers, "get_provider_options", get_provider_options)


class TestUpdateSettingsChecksLive:
    def changed(self, **fields: Any) -> Any:
        chat = ModelSettings(adapter="pi", model="new-model", thinking_level="default",
                             compaction_tokens=48000)
        chat = chat.model_copy(update=fields)
        return put_body(workflow_settings(chat=chat))

    async def test_a_model_the_live_discovery_no_longer_offers_answers_422_though_the_stored_list_has_it(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        # requirement: FR-311
        store = FakeStore({"pi": stored_entry("pi", [model("new-model")], PI_AT)})
        install_storage(monkeypatch, store)
        queried: list[Any] = []
        install_live(monkeypatch, {
            "pi": ProviderOptions(label="Pi", models=[model("other-model")]),
            "claude": ProviderOptions(label="Claude", models=[model("c")]),
        }, queried)
        calls = install_discovery(monkeypatch, {"pi": fixed([model("other-model")]),
                                                "claude": fixed([model("c")])})
        body = self.changed()

        status, detail = await put_outcome(body)

        assert status == 422, f"the stored list must not be trusted; got {status}: {detail}"
        assert queried, "the live discovery was not consulted"
        assert "pi" in calls, f"the provider of the changed workflow was not discovered: {calls}"
        assert store.saved_lists == [], "the check against the live discovery stores no list"
        assert store.saved_settings == [], "nothing is saved when the model is not offered"

    async def test_a_thinking_level_the_live_discovery_does_not_offer_answers_422(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        # requirement: FR-311
        store = FakeStore({"pi": stored_entry("pi", [model("new-model", ["default", "high"])],
                                              PI_AT)})
        install_storage(monkeypatch, store)
        queried: list[Any] = []
        live_models = [model("new-model", ["default"])]
        install_live(monkeypatch, {"pi": ProviderOptions(label="Pi", models=live_models),
                                   "claude": ProviderOptions(label="Claude", models=[])},
                     queried)
        calls = install_discovery(monkeypatch, {"pi": fixed(live_models), "claude": fixed([])})
        body = self.changed(thinking_level="high")

        status, detail = await put_outcome(body)

        assert status == 422, f"got {status}: {detail}"
        assert queried, "the live discovery (get_provider_options) was not consulted"
        assert "pi" in calls, f"the provider of the changed workflow was not discovered: {calls}"
        assert store.saved_lists == [], "the check against the live discovery stores no list"
        assert store.saved_settings == []

    async def test_a_failed_live_discovery_answers_503_with_the_provider_error(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        # requirement: FR-311
        store = FakeStore({"pi": stored_entry("pi", [model("new-model")], PI_AT)})
        install_storage(monkeypatch, store)
        queried: list[Any] = []
        install_live(monkeypatch, {
            "pi": ProviderOptions(label="Pi", models=[], error="pi is unreachable"),
            "claude": ProviderOptions(label="Claude", models=[]),
        }, queried)
        calls = install_discovery(monkeypatch, {"pi": failing("pi is unreachable"),
                                                "claude": fixed([])})
        body = self.changed()

        status, detail = await put_outcome(body)

        assert status == 503, f"got {status}: {detail}"
        assert "pi is unreachable" in str(detail)
        assert "pi" in calls, f"the provider of the changed workflow was not discovered: {calls}"
        assert store.saved_lists == [], "the check against the live discovery stores no list"
        assert store.saved_settings == []

    async def test_a_model_the_live_discovery_offers_is_saved_and_unchanged_workflows_are_not_checked(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        # requirement: FR-311
        # The stored list is stale: it lacks the model the provider offers now.
        store = FakeStore({"pi": stored_entry("pi", [model("old-model")], PI_AT)})
        install_storage(monkeypatch, store)
        queried: list[Any] = []
        live_models = [model("new-model", ["default", "high"])]
        install_live(monkeypatch, {"pi": ProviderOptions(label="Pi", models=live_models),
                                   "claude": ProviderOptions(label="Claude", models=[])},
                     queried)
        calls = install_discovery(monkeypatch, {"pi": fixed(live_models), "claude": fixed([])})
        body = self.changed(thinking_level="high")

        status, detail = await put_outcome(body)

        assert status == 200, f"got {status}: {detail}"
        assert queried and "pi" in calls, f"the live discovery did not run: {calls}"
        assert store.saved_lists == [], "the check against the live discovery stores no list"
        assert len(store.saved_settings) == 1, "the settings are saved once"
        saved = store.saved_settings[0].workflows
        assert saved["chat"].model == "new-model"
        assert saved["chat"].thinking_level == "high"
        assert saved["requirements"].model == "old-model", (
            "a workflow whose settings did not change is left as it is, "
            "though the live discovery no longer offers its model")
