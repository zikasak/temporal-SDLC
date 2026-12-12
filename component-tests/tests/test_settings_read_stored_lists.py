"""GET /settings answers from the stored provider lists without any provider discovery.

Seam: app.api.routes.settings.read_settings (with app.settings.providers.PROVIDERS and
get_provider_options replaced by discoveries that never finish).

Faked collaborators: the storage reads (first_user_id, get_stored_endpoint, get_settings,
get_agent_settings, the build cache's get_stored, get_provider_lists) and every provider
discovery. The pure helpers (endpoint.view, build_cache.view, the labels, http_error) run as
they are.
"""
from __future__ import annotations

import asyncio
import inspect
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from app.api.routes import settings as settings_route
from app.auth import storage as auth_storage
from app.settings import build_cache, endpoint, providers, storage
from app.settings.models import AgentSettings, ModelSettings, WorkflowSettings
from helpers import patch_everywhere

WORKFLOW_TYPES = [
    "chat", "requirements", "requirements_review", "api_design", "implementation",
    "test_generation", "diagnosis", "documentation", "review", "routing",
]
ADMIN = {"id": 1}


def _stored_list(label: str, model_id: str, refreshed_at: datetime) -> dict[str, Any]:
    return {
        "label": label, "error": None, "hint": None,
        "refreshed_at": refreshed_at.isoformat(),
        "models": [{"id": model_id, "label": model_id.upper(),
                    "thinking_levels": ["default", "high"], "context_window": 200000}],
    }


class Discoveries:
    """Every provider discovery: records the call, then never finishes."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for adapter, (label, _discover) in dict(providers.PROVIDERS).items():
            async def never(*_args: Any, _adapter: str = adapter) -> list[providers.ModelOption]:
                self.calls.append(_adapter)
                await asyncio.Event().wait()
                return []
            monkeypatch.setitem(providers.PROVIDERS, adapter, (label, never))

        async def never_options(*_args: Any, **_kwargs: Any) -> dict[str, providers.ProviderOptions]:
            self.calls.append("get_provider_options")
            await asyncio.Event().wait()
            return {}

        async def never_refresh(*_args: Any, **_kwargs: Any) -> dict[str, providers.ProviderOptions]:
            self.calls.append("refresh_provider_options")
            await asyncio.Event().wait()
            return {}

        modules = [settings_route, providers]
        patch_everywhere(monkeypatch, modules, "get_provider_options", never_options)
        patch_everywhere(monkeypatch, modules, "refresh_provider_options", never_refresh)


def _install_storage(monkeypatch: pytest.MonkeyPatch, lists: dict[str, dict[str, Any]]) -> None:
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

    async def get_provider_lists() -> dict[str, dict[str, Any]]:
        return lists

    modules = [settings_route, auth_storage, storage, endpoint, build_cache]
    patch_everywhere(monkeypatch, modules, "first_user_id", first_user_id)
    patch_everywhere(monkeypatch, [settings_route, endpoint], "get_stored_endpoint", no_endpoint)
    patch_everywhere(monkeypatch, [settings_route, storage], "get_settings", get_settings)
    patch_everywhere(monkeypatch, [settings_route, storage], "get_agent_settings", get_agent_settings)
    patch_everywhere(monkeypatch, [settings_route, build_cache], "get_stored", no_registry)
    patch_everywhere(monkeypatch, [settings_route, storage], "get_provider_lists", get_provider_lists)


def _plain_read_arguments() -> dict[str, Any]:
    """The arguments of a plain GET /settings. If the function takes a `refresh` flag (a query
    parameter), a direct call would receive FastAPI's default object, which is truthy, so the
    flag is passed explicitly as false."""
    arguments: dict[str, Any] = {"user": ADMIN}
    if "refresh" in inspect.signature(settings_route.read_settings).parameters:
        arguments["refresh"] = False
    return arguments


async def _read(what: str) -> dict[str, Any]:
    try:
        return await asyncio.wait_for(settings_route.read_settings(**_plain_read_arguments()), timeout=5)
    except asyncio.TimeoutError:
        raise AssertionError(f"timed out: GET /settings waited for a provider's discovery ({what})") from None


class TestReadSettingsFromTheDatabase:
    async def test_fresh_stored_lists_are_answered_and_no_discovery_is_called(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # requirement: TR-22, FR-307
        monkeypatch.delenv("PROVIDER_LISTS_MAX_AGE_SECONDS", raising=False)
        discoveries = Discoveries()
        discoveries.install(monkeypatch)
        refreshed = datetime.now(timezone.utc) - timedelta(minutes=1)
        _install_storage(monkeypatch, {
            "pi": _stored_list("Pi", "pi-a", refreshed),
            "claude": _stored_list("Claude", "sonnet", refreshed),
        })

        answer = await _read("lists younger than the maximum age")

        assert discoveries.calls == []
        assert [m["id"] for m in answer["providers"]["pi"]["models"]] == ["pi-a"]
        assert [m["id"] for m in answer["providers"]["claude"]["models"]] == ["sonnet"]
        assert datetime.fromisoformat(answer["providers"]["pi"]["refreshed_at"]) == refreshed
        assert answer["provider_max_age_seconds"] == 3600
        assert set(answer["workflows"]) == set(WORKFLOW_TYPES)

    async def test_stale_stored_lists_are_answered_without_waiting_for_discovery(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # requirement: NFR-19, FR-307
        discoveries = Discoveries()
        discoveries.install(monkeypatch)
        refreshed = datetime.now(timezone.utc) - timedelta(days=3)
        _install_storage(monkeypatch, {"pi": _stored_list("Pi", "pi-a", refreshed)})

        answer = await _read("lists older than the maximum age")

        assert [m["id"] for m in answer["providers"]["pi"]["models"]] == ["pi-a"]
        assert datetime.fromisoformat(answer["providers"]["pi"]["refreshed_at"]) == refreshed
        # an adapter with no stored list is listed empty, with no time
        claude = answer["providers"]["claude"]
        assert claude["models"] == []
        assert claude["error"] is None
        assert claude["refreshed_at"] is None
        # the openai adapter is offered only while an endpoint is saved, and none is
        assert "openai" not in answer["providers"]
