"""The endpoint the Settings tab calls to refresh the provider lists stores what it discovers.

Seam: the declared `router` of app.api.routes.settings, mounted in a FastAPI app with the user
dependency satisfied, and driven over ASGI. The refresh is the router's GET .../providers route
when it has one, otherwise GET /settings with refresh=true.

Faked collaborators: the discovery of every PROVIDERS entry and the storage functions
(save_provider_list, get_provider_lists, first_user_id, get_stored_endpoint, get_settings,
get_agent_settings, the build cache's get_stored); the fake storage keeps what it is given, as the
database would. The pure helpers run as they are.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from app.api.routes import settings as settings_route
from app.auth import storage as auth_storage
from app.settings import build_cache, endpoint, providers, storage
from app.settings.models import AgentSettings, ModelSettings, WorkflowSettings
from helpers import bounded, patch_everywhere

WORKFLOW_TYPES = [
    "chat", "requirements", "requirements_review", "api_design", "implementation",
    "test_generation", "diagnosis", "documentation", "review", "routing",
]
ADMIN = {"id": 1}
OLD_AT = "2026-01-01T00:00:00+00:00"


class FakeDatabase:
    """save_provider_list and get_provider_lists over a dict, as the database would answer."""

    def __init__(self, stored: dict[str, dict[str, Any]] | None = None) -> None:
        self.stored: dict[str, dict[str, Any]] = dict(stored or {})
        self.saves: list[tuple[str, datetime]] = []

    async def save_provider_list(self, adapter: str, options: dict[str, Any], discovered_at: datetime) -> None:
        self.saves.append((adapter, discovered_at))
        self.stored[adapter] = {**options, "refreshed_at": discovered_at.isoformat()}

    async def get_provider_lists(self) -> dict[str, dict[str, Any]]:
        return {adapter: dict(options) for adapter, options in self.stored.items()}


def _install(monkeypatch: pytest.MonkeyPatch, database: FakeDatabase) -> None:
    async def first_user_id() -> int | None:
        return 1

    async def no_endpoint() -> None:
        return None

    async def no_registry() -> None:
        return None

    async def get_settings() -> WorkflowSettings:
        model = ModelSettings(adapter="pi", model="pi-a", thinking_level="high", compaction_tokens=48000)
        return WorkflowSettings.model_validate({"workflows": {t: model for t in WORKFLOW_TYPES}})

    async def get_agent_settings() -> AgentSettings:
        return AgentSettings(contract_embed_chars=32000, agents_md_chars=32000)

    modules = [settings_route, auth_storage, storage, endpoint, build_cache, providers]
    patch_everywhere(monkeypatch, modules, "first_user_id", first_user_id)
    patch_everywhere(monkeypatch, modules, "get_stored_endpoint", no_endpoint)
    patch_everywhere(monkeypatch, modules, "get_settings", get_settings)
    patch_everywhere(monkeypatch, modules, "get_agent_settings", get_agent_settings)
    patch_everywhere(monkeypatch, [settings_route, build_cache], "get_stored", no_registry)
    patch_everywhere(monkeypatch, modules, "save_provider_list", database.save_provider_list)
    patch_everywhere(monkeypatch, modules, "get_provider_lists", database.get_provider_lists)

    for adapter in list(providers.PROVIDERS):
        async def discover(*_args: Any, _adapter: str = adapter) -> list[providers.ModelOption]:
            model_id = f"{_adapter}-live"
            return [providers.ModelOption(id=model_id, label=model_id.upper(),
                                          thinking_levels=["default", "high"])]
        monkeypatch.setitem(providers.PROVIDERS, adapter, (adapter.title(), discover))


def _app_and_refresh_url() -> tuple[FastAPI, str]:
    """The router mounted as the service mounts it, and the URL of its refresh."""
    routes = list(settings_route.router.routes)
    read = next(r for r in routes if getattr(r, "name", None) == "read_settings")
    prefix = "" if read.path else "/settings"
    base = prefix + read.path
    has_providers_route = any(
        getattr(r, "path", None) == read.path + "/providers" and "GET" in (getattr(r, "methods", None) or ())
        for r in routes
    )

    app = FastAPI()
    app.include_router(settings_route.router, prefix=prefix)
    # the user dependency (and any dependency of the router that only guards it) is satisfied
    for route in routes:
        dependant = getattr(route, "dependant", None)
        if dependant is None:
            continue
        for dependency in dependant.dependencies:
            if dependency.name in (None, "user"):
                app.dependency_overrides[dependency.call] = lambda: ADMIN
    return app, (base + "/providers" if has_providers_route else base + "?refresh=true")


def _providers_of(body: dict[str, Any]) -> dict[str, Any]:
    """The providers object of the answer: the whole settings answer carries it under `providers`."""
    if "workflows" in body and "providers" in body:
        return body["providers"]  # type: ignore[no-any-return]
    return body


class TestRefreshEndpointStoresDiscoveries:
    async def test_a_successful_discovery_is_saved_with_a_time_close_to_now_and_answered(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # requirement: FR-307, FR-310
        database = FakeDatabase()
        _install(monkeypatch, database)
        app, url = _app_and_refresh_url()

        before = datetime.now(timezone.utc)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await bounded(client.get(url), "the refresh endpoint did not answer")
        after = datetime.now(timezone.utc)

        assert response.status_code == 200, response.text
        saved = {adapter: at for adapter, at in database.saves}
        for adapter in ("pi", "claude"):
            assert adapter in saved, f"the discovery of {adapter} was not saved"
            assert before - timedelta(seconds=1) <= saved[adapter] <= after + timedelta(seconds=1)
            assert saved[adapter].tzinfo is not None
            assert [m["id"] for m in database.stored[adapter]["models"]] == [f"{adapter}-live"]

        answered = _providers_of(response.json())
        for adapter in ("pi", "claude"):
            assert [m["id"] for m in answered[adapter]["models"]] == [f"{adapter}-live"]
            shown = datetime.fromisoformat(answered[adapter]["refreshed_at"])
            assert before - timedelta(seconds=1) <= shown <= after + timedelta(seconds=1)
            assert answered[adapter]["error"] is None

    async def test_it_discovers_whatever_the_age_of_the_stored_lists(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # requirement: FR-310, FR-307
        fresh = (datetime.now(timezone.utc) - timedelta(seconds=30)).isoformat()
        database = FakeDatabase({
            "pi": {"label": "Pi", "error": None, "hint": None, "refreshed_at": fresh,
                   "models": [{"id": "pi-stored", "label": "PI-STORED",
                               "thinking_levels": ["default"], "context_window": None}]},
        })
        _install(monkeypatch, database)
        app, url = _app_and_refresh_url()

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await bounded(client.get(url), "the refresh endpoint did not answer")

        assert response.status_code == 200, response.text
        assert "pi" in {adapter for adapter, _at in database.saves}, "a fresh stored list was not refreshed"
        answered = _providers_of(response.json())
        assert [m["id"] for m in answered["pi"]["models"]] == ["pi-live"]
        assert datetime.fromisoformat(answered["pi"]["refreshed_at"]) > datetime.fromisoformat(fresh)
