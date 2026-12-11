"""Provider model lists kept in the database (FR-307, FR-309, FR-310, FR-311, NFR-19, TR-21).

Seams: app.api.routes.settings (read_settings, read_providers, update_settings) and
app.settings.providers (refresh_provider_options, provider_options_max_age_seconds).

Faked collaborators: the discovery functions of the PROVIDERS entries, the stored provider
lists and the saved settings of app.settings.storage, the saved OpenAI endpoint, the build
cache registry and the administrator lookup. Everything else of the seams runs as it is.
"""
from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, TypeVar

import pytest
from fastapi import HTTPException

import app.api.routes.settings as settings_routes
import app.auth.storage as auth_storage
import app.settings.build_cache as build_cache
import app.settings.endpoint as endpoint_module
import app.settings.providers as providers
import app.settings.storage as storage
from app.settings.models import AgentSettings, ModelSettings, WorkflowSettings
from app.settings.providers import ModelOption, ProviderOptions

from helpers import patch_everywhere

T = TypeVar("T")

# The modules that may hold a collaborator under its own name (imported by name).
MODULES = [storage, providers, settings_routes, endpoint_module, build_cache, auth_storage]

WORKFLOW_TYPES = [
    "chat", "requirements", "requirements_review", "api_design", "implementation",
    "test_generation", "diagnosis", "documentation", "review", "routing",
]

ADMIN = {"id": 1, "user_id": 1, "login": "admin@example.com", "is_admin": True}

HANG = object()


def option(model_id: str, levels: tuple[str, ...] = ("default", "high"),
           window: int | None = 200000) -> ModelOption:
    return ModelOption(id=model_id, label=model_id.upper(), thinking_levels=list(levels),
                       context_window=window)


def workflow_settings(**overrides: ModelSettings) -> WorkflowSettings:
    """Every workflow type on pi / alpha / default, except the given ones."""
    workflows = {
        kind: ModelSettings(adapter="pi", model="alpha", thinking_level="default",
                            compaction_tokens=48000)
        for kind in WORKFLOW_TYPES
    }
    workflows.update(overrides)
    return WorkflowSettings(workflows=workflows)  # type: ignore[arg-type]


class SettingsUpdate(WorkflowSettings):
    """A PUT /settings body with only its workflow section set (the other sections absent)."""
    agent: AgentSettings | None = None
    openai_endpoint: Any = None
    build_cache: Any = None


def update_of(settings: WorkflowSettings) -> SettingsUpdate:
    return SettingsUpdate(workflows=settings.workflows)


def plain(value: Any) -> Any:
    """A response as plain JSON-like data, whether the route returns a model or a dict."""
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    return value


async def bounded(awaitable: Awaitable[T], what: str) -> T:
    try:
        return await asyncio.wait_for(awaitable, timeout=5)
    except asyncio.TimeoutError:
        pytest.fail(f"{what} did not answer within 5 seconds")


class World:
    """The faked collaborators of the settings seams, recording what the code calls."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.stored: dict[str, dict[str, Any]] = {}
        self.saved_lists: list[tuple[str, dict[str, Any], datetime]] = []
        self.saved_settings: list[WorkflowSettings] = []
        self.current = workflow_settings()
        self.outcomes: dict[str, Any] = {"pi": [option("alpha")], "claude": [option("sonnet")]}
        self.discoveries: list[str] = []
        self.forbidden_calls: list[str] = []

        assert "pi" in providers.PROVIDERS and "claude" in providers.PROVIDERS
        for adapter in ("pi", "claude", "openai"):
            if adapter in providers.PROVIDERS:
                label = providers.PROVIDERS[adapter][0]
                monkeypatch.setitem(providers.PROVIDERS, adapter, (label, self._discover(adapter)))

        async def get_stored_provider_options() -> dict[str, dict[str, Any]]:
            return {name: dict(entry) for name, entry in self.stored.items()}

        async def save_provider_options(adapter: str, options: dict[str, Any],
                                        discovered_at: datetime) -> None:
            self.saved_lists.append((adapter, options, discovered_at))
            self.stored[adapter] = {"options": options, "discovered_at": discovered_at}

        async def get_settings() -> WorkflowSettings:
            return self.current

        async def get_agent_settings() -> AgentSettings:
            return AgentSettings(contract_embed_chars=32000, agents_md_chars=32000)

        async def save_settings(settings: WorkflowSettings, endpoint: object = ...,
                                encrypted_api_key: bytes | None = None,
                                agent: AgentSettings | None = None) -> WorkflowSettings:
            self.saved_settings.append(settings)
            self.current = settings
            return settings

        async def get_stored_endpoint() -> None:
            return None

        def resolve(stored: object) -> None:
            return None

        async def get_stored() -> None:
            return None

        async def first_user_id() -> int:
            return 1

        # The storage functions of the added seam are set strictly: they must exist.
        monkeypatch.setattr(storage, "get_stored_provider_options", get_stored_provider_options)
        monkeypatch.setattr(storage, "save_provider_options", save_provider_options)
        for name, fake in [
            ("get_stored_provider_options", get_stored_provider_options),
            ("save_provider_options", save_provider_options),
            ("get_settings", get_settings),
            ("get_agent_settings", get_agent_settings),
            ("save_settings", save_settings),
            ("get_stored_endpoint", get_stored_endpoint),
            ("resolve", resolve),
            ("get_stored", get_stored),
            ("first_user_id", first_user_id),
        ]:
            patch_everywhere(monkeypatch, MODULES, name, fake)

    def _discover(self, adapter: str) -> Any:
        async def discover(*args: Any, **kwargs: Any) -> list[ModelOption]:
            self.discoveries.append(adapter)
            outcome = self.outcomes[adapter]
            if outcome is HANG:
                await asyncio.sleep(3600)
            if isinstance(outcome, BaseException):
                raise outcome
            return list(outcome)
        return discover

    def forbid_discovery(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Make any discovery that is run recorded, and a hanging or failing one at that."""
        self.outcomes = {"pi": HANG, "claude": RuntimeError("provider down")}

        async def no_discovery(*args: Any, **kwargs: Any) -> dict[str, ProviderOptions]:
            self.forbidden_calls.append("discovery function called")
            await asyncio.sleep(3600)
            return {}

        for name in ("get_provider_options", "refresh_provider_options"):
            patch_everywhere(monkeypatch, MODULES, name, no_discovery)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    return World(monkeypatch)


def stored_entry(models: list[ModelOption], when: datetime, label: str = "Stored label",
                 error: str | None = None) -> dict[str, Any]:
    options = ProviderOptions(label=label, models=models, error=error)
    return {"options": options.model_dump(), "discovered_at": when}


class TestRefreshProviderOptions:
    async def test_stores_each_successful_discovery_with_a_timezone_aware_time(
            self, world: World) -> None:
        # requirement: FR-307
        pi_models = [option("alpha"), option("beta", ("default",))]
        claude_models = [option("sonnet", ("low", "high"))]
        world.outcomes = {"pi": pi_models, "claude": claude_models}

        before = datetime.now(timezone.utc)
        result = await bounded(providers.refresh_provider_options(), "the refresh")
        after = datetime.now(timezone.utc)

        saved = {adapter: (options, when) for adapter, options, when in world.saved_lists}
        assert set(saved) == {"pi", "claude"}
        assert saved["pi"][0]["models"] == [m.model_dump() for m in pi_models]
        assert saved["claude"][0]["models"] == [m.model_dump() for m in claude_models]
        for _, when in saved.values():
            assert when.tzinfo is not None, "the time of the discovery is not timezone-aware"
            assert before <= when <= after
        assert result["pi"].models == pi_models
        assert result["claude"].models == claude_models

    async def test_a_failed_provider_keeps_its_stored_list_and_reports_the_error(
            self, world: World) -> None:
        # requirement: FR-309
        stored_models = [option("alpha"), option("old-model")]
        stored_at = datetime.now(timezone.utc) - timedelta(minutes=30)
        world.stored["pi"] = stored_entry(stored_models, stored_at)
        world.outcomes = {"pi": RuntimeError("pi cannot be reached"), "claude": [option("sonnet")]}

        result = await bounded(providers.refresh_provider_options(), "the refresh")

        assert [adapter for adapter, _, _ in world.saved_lists] == ["claude"]
        assert world.stored["pi"]["discovered_at"] == stored_at
        assert result["pi"].models == stored_models
        assert result["pi"].error is not None and "pi cannot be reached" in result["pi"].error
        assert result["claude"].error is None
        assert [m.id for m in result["claude"].models] == ["sonnet"]

    async def test_a_timed_out_provider_keeps_its_stored_list(self, world: World) -> None:
        # requirement: FR-309
        stored_models = [option("alpha")]
        stored_at = datetime.now(timezone.utc) - timedelta(hours=2)
        world.stored["pi"] = stored_entry(stored_models, stored_at)
        world.outcomes = {"pi": TimeoutError("pi timed out"), "claude": [option("sonnet")]}

        result = await bounded(providers.refresh_provider_options(), "the refresh")

        assert [adapter for adapter, _, _ in world.saved_lists] == ["claude"]
        assert world.stored["pi"]["discovered_at"] == stored_at
        assert result["pi"].models == stored_models
        assert result["pi"].error, "the timeout is not reported as the provider's error"

    async def test_a_provider_reporting_no_models_keeps_its_stored_list(
            self, world: World) -> None:
        # requirement: FR-309
        stored_models = [option("alpha"), option("beta")]
        world.stored["pi"] = stored_entry(
            stored_models, datetime.now(timezone.utc) - timedelta(minutes=5))
        world.outcomes = {"pi": [], "claude": [option("sonnet")]}

        result = await bounded(providers.refresh_provider_options(), "the refresh")

        assert [adapter for adapter, _, _ in world.saved_lists] == ["claude"]
        assert world.stored["pi"]["options"]["models"] == [m.model_dump() for m in stored_models]
        assert result["pi"].models == stored_models
        assert result["pi"].error, "an empty discovery is not reported as an error"

    async def test_a_failed_provider_with_no_stored_list_has_no_models_and_the_error(
            self, world: World) -> None:
        # requirement: FR-309
        world.outcomes = {"pi": RuntimeError("pi is down"), "claude": [option("sonnet")]}

        result = await bounded(providers.refresh_provider_options(), "the refresh")

        assert [adapter for adapter, _, _ in world.saved_lists] == ["claude"]
        assert result["pi"].models == []
        assert result["pi"].error is not None and "pi is down" in result["pi"].error

    async def test_the_stored_entries_stay_selectable_after_a_failure(self, world: World) -> None:
        # requirement: FR-309
        stored_models = [option("alpha", ("default", "high"))]
        world.stored["pi"] = stored_entry(
            stored_models, datetime.now(timezone.utc) - timedelta(minutes=1))
        world.outcomes = {"pi": RuntimeError("pi is down"), "claude": [option("sonnet")]}

        result = await bounded(providers.refresh_provider_options(), "the refresh")

        # Nothing of the stored entries is changed by the failure: ids, labels and levels.
        assert result["pi"].models[0].id == "alpha"
        assert result["pi"].models[0].thinking_levels == ["default", "high"]
        assert result["pi"].models[0].label == stored_models[0].label


class TestReadSettings:
    async def test_providers_come_from_the_stored_lists_with_their_time(
            self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
        # requirement: FR-307
        stored_at = datetime(2026, 12, 11, 9, 30, 0, tzinfo=timezone.utc)
        world.stored["pi"] = stored_entry([option("alpha"), option("beta")], stored_at,
                                          label="Pi stored")
        world.forbid_discovery(monkeypatch)

        view = plain(await bounded(settings_routes.read_settings(user=ADMIN), "GET /settings"))

        pi = view["providers"]["pi"]
        assert [m["id"] for m in pi["models"]] == ["alpha", "beta"]
        assert pi["label"] == "Pi stored"
        assert datetime.fromisoformat(pi["discovered_at"]) == stored_at
        assert world.discoveries == []
        assert world.forbidden_calls == []

    async def test_an_adapter_with_no_stored_list_has_no_models_and_no_time(
            self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
        # requirement: FR-307
        world.stored["pi"] = stored_entry(
            [option("alpha")], datetime.now(timezone.utc) - timedelta(minutes=1))
        world.forbid_discovery(monkeypatch)

        view = plain(await bounded(settings_routes.read_settings(user=ADMIN), "GET /settings"))

        claude = view["providers"]["claude"]
        assert claude["models"] == []
        assert claude["discovered_at"] is None
        assert not claude.get("error")
        assert world.discoveries == []

    async def test_answers_at_once_while_every_provider_hangs(
            self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
        # requirement: NFR-19
        stored_at = datetime.now(timezone.utc) - timedelta(minutes=10)
        world.stored["pi"] = stored_entry([option("alpha")], stored_at)
        world.stored["claude"] = stored_entry([option("sonnet")], stored_at)
        world.current = workflow_settings(
            chat=ModelSettings(adapter="pi", model="alpha", thinking_level="high",
                               compaction_tokens=48000))
        world.forbid_discovery(monkeypatch)
        world.outcomes = {"pi": HANG, "claude": HANG}

        started = time.monotonic()
        view = plain(await bounded(settings_routes.read_settings(user=ADMIN), "GET /settings"))
        elapsed = time.monotonic() - started

        assert elapsed < 3
        assert world.discoveries == []
        assert view["workflows"]["chat"]["model"] == "alpha"
        assert view["workflows"]["chat"]["thinking_level"] == "high"
        assert [m["id"] for m in view["providers"]["pi"]["models"]] == ["alpha"]
        assert [m["id"] for m in view["providers"]["claude"]["models"]] == ["sonnet"]

    async def test_answers_while_every_provider_fails(
            self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
        # requirement: NFR-19
        world.stored["pi"] = stored_entry(
            [option("alpha")], datetime.now(timezone.utc) - timedelta(days=2))
        world.forbid_discovery(monkeypatch)
        world.outcomes = {"pi": RuntimeError("pi is down"), "claude": RuntimeError("claude is down")}

        view = plain(await bounded(settings_routes.read_settings(user=ADMIN), "GET /settings"))

        assert world.discoveries == []
        pi = view["providers"]["pi"]
        assert [m["id"] for m in pi["models"]] == ["alpha"]
        assert not pi.get("error")


class TestReadProviders:
    async def test_refreshes_at_once_and_stores_the_results_even_when_a_recent_list_is_stored(
            self, world: World) -> None:
        # requirement: FR-310
        recent = datetime.now(timezone.utc) - timedelta(seconds=30)
        world.stored["pi"] = stored_entry([option("old-model")], recent)
        world.outcomes = {"pi": [option("alpha"), option("new-model")],
                          "claude": [option("sonnet")]}

        before = datetime.now(timezone.utc)
        response = plain(await bounded(settings_routes.read_providers(), "GET /settings/providers"))
        after = datetime.now(timezone.utc)

        assert "pi" in world.discoveries and "claude" in world.discoveries
        saved = {adapter: (options, when) for adapter, options, when in world.saved_lists}
        assert [m["id"] for m in saved["pi"][0]["models"]] == ["alpha", "new-model"]
        assert [m["id"] for m in saved["claude"][0]["models"]] == ["sonnet"]
        for _, when in saved.values():
            assert when.tzinfo is not None
            assert before <= when <= after
        assert [m["id"] for m in response["pi"]["models"]] == ["alpha", "new-model"]
        assert [m["id"] for m in response["claude"]["models"]] == ["sonnet"]

    async def test_a_failed_provider_is_answered_with_its_stored_list_and_the_error(
            self, world: World) -> None:
        # requirement: FR-310, FR-309
        world.stored["pi"] = stored_entry(
            [option("alpha")], datetime.now(timezone.utc) - timedelta(hours=3))
        world.outcomes = {"pi": RuntimeError("pi is down"), "claude": [option("sonnet")]}

        response = plain(await bounded(settings_routes.read_providers(), "GET /settings/providers"))

        assert [adapter for adapter, _, _ in world.saved_lists] == ["claude"]
        assert [m["id"] for m in response["pi"]["models"]] == ["alpha"]
        assert "pi is down" in response["pi"]["error"]


class TestUpdateSettings:
    async def test_a_model_the_live_discovery_no_longer_offers_is_refused(
            self, world: World) -> None:
        # requirement: FR-311
        world.stored["pi"] = stored_entry(
            [option("alpha"), option("beta")], datetime.now(timezone.utc) - timedelta(minutes=1))
        world.outcomes = {"pi": [option("alpha")], "claude": [option("sonnet")]}
        wanted = workflow_settings(
            chat=ModelSettings(adapter="pi", model="beta", thinking_level="default",
                               compaction_tokens=48000))

        with pytest.raises(HTTPException) as refused:
            await bounded(settings_routes.update_settings(update_of(wanted), user=ADMIN),
                          "PUT /settings")

        assert refused.value.status_code == 422
        assert "pi" in world.discoveries
        assert world.saved_settings == []

    async def test_a_thinking_level_the_live_discovery_no_longer_offers_is_refused(
            self, world: World) -> None:
        # requirement: FR-311
        world.stored["pi"] = stored_entry(
            [option("alpha", ("default", "high"))],
            datetime.now(timezone.utc) - timedelta(minutes=1))
        world.outcomes = {"pi": [option("alpha", ("default",))], "claude": [option("sonnet")]}
        wanted = workflow_settings(
            chat=ModelSettings(adapter="pi", model="alpha", thinking_level="high",
                               compaction_tokens=48000))

        with pytest.raises(HTTPException) as refused:
            await bounded(settings_routes.update_settings(update_of(wanted), user=ADMIN),
                          "PUT /settings")

        assert refused.value.status_code == 422
        # The refusal comes from the live discovery of the provider, not from the stored list.
        assert "pi" in world.discoveries
        assert world.saved_settings == []

    async def test_a_failed_live_discovery_answers_503_with_the_providers_error(
            self, world: World) -> None:
        # requirement: FR-311
        world.stored["pi"] = stored_entry(
            [option("alpha"), option("beta")], datetime.now(timezone.utc) - timedelta(minutes=1))
        world.outcomes = {"pi": RuntimeError("pi cannot be reached"), "claude": [option("sonnet")]}
        wanted = workflow_settings(
            chat=ModelSettings(adapter="pi", model="beta", thinking_level="default",
                               compaction_tokens=48000))

        with pytest.raises(HTTPException) as refused:
            await bounded(settings_routes.update_settings(update_of(wanted), user=ADMIN),
                          "PUT /settings")

        assert refused.value.status_code == 503
        assert "pi cannot be reached" in str(refused.value.detail)
        assert world.saved_settings == []

    async def test_a_model_the_live_discovery_offers_is_saved_although_the_stored_list_lacks_it(
            self, world: World) -> None:
        # requirement: FR-311
        world.stored["pi"] = stored_entry(
            [option("alpha")], datetime.now(timezone.utc) - timedelta(hours=5))
        world.outcomes = {"pi": [option("alpha"), option("gamma")], "claude": [option("sonnet")]}
        wanted = workflow_settings(
            chat=ModelSettings(adapter="pi", model="gamma", thinking_level="high",
                               compaction_tokens=48000))

        await bounded(settings_routes.update_settings(update_of(wanted), user=ADMIN),
                      "PUT /settings")

        assert "pi" in world.discoveries
        assert len(world.saved_settings) == 1
        saved_chat = world.saved_settings[0].workflows["chat"]
        assert (saved_chat.model, saved_chat.thinking_level) == ("gamma", "high")


class TestMaxAge:
    def test_is_one_hour_when_the_variable_is_not_set(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        # requirement: TR-21
        monkeypatch.delenv("PROVIDER_OPTIONS_MAX_AGE_SECONDS", raising=False)
        assert providers.provider_options_max_age_seconds() == 3600.0

    def test_is_one_hour_when_the_variable_is_empty(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        # requirement: TR-21
        monkeypatch.setenv("PROVIDER_OPTIONS_MAX_AGE_SECONDS", "")
        assert providers.provider_options_max_age_seconds() == 3600.0

    def test_is_the_configured_number_of_seconds(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # requirement: TR-21
        monkeypatch.setenv("PROVIDER_OPTIONS_MAX_AGE_SECONDS", "900")
        assert providers.provider_options_max_age_seconds() == 900.0

    def test_is_read_at_each_call(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # requirement: TR-21
        monkeypatch.setenv("PROVIDER_OPTIONS_MAX_AGE_SECONDS", "120")
        assert providers.provider_options_max_age_seconds() == 120.0
        monkeypatch.setenv("PROVIDER_OPTIONS_MAX_AGE_SECONDS", "7200.5")
        assert providers.provider_options_max_age_seconds() == 7200.5
        monkeypatch.delenv("PROVIDER_OPTIONS_MAX_AGE_SECONDS")
        assert providers.provider_options_max_age_seconds() == 3600.0
