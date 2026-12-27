"""Provider model lists are stored in the database and GET /settings answers from it.

Seams: app.settings.providers (refresh_provider_options, lists_max_age_seconds, MAX_AGE_ENV,
PROVIDERS) and app.api.routes.settings.read_settings.

The collaborators faked are the discoveries of PROVIDERS, get_provider_options, the storage
functions (save_provider_list, get_provider_lists, get_settings, get_agent_settings), the
first account lookup, the stored OpenAI endpoint and the stored build cache registry. The
pure helpers the route uses run as they are.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

import app.api.routes.settings as settings_route
import app.auth.storage as auth_storage
import app.settings.build_cache as build_cache
import app.settings.endpoint as endpoint_module
import app.settings.providers as providers
import app.settings.storage as settings_storage
from app.settings.models import AgentSettings, WorkflowSettings

from helpers import patch_everywhere

WORKFLOW_TYPES = [
    "chat", "requirements", "requirements_review", "api_design", "implementation",
    "test_generation", "diagnosis", "documentation", "review", "routing",
]


def _model(model_id: str, label: str) -> dict[str, Any]:
    return {"id": model_id, "label": label, "thinking_levels": ["default", "high"],
            "context_window": None}


def _stored(label: str, ids: list[str], refreshed_at: datetime) -> dict[str, Any]:
    return {
        "label": label, "models": [_model(i, i.upper()) for i in ids],
        "error": None, "hint": None, "refreshed_at": refreshed_at.isoformat(),
    }


def _ids(models: list[Any]) -> list[str]:
    return [m["id"] if isinstance(m, dict) else m.id for m in models]


def _instant(value: str | datetime) -> datetime:
    parsed = datetime.fromisoformat(value) if isinstance(value, str) else value
    assert parsed.tzinfo is not None, f"{value!r} is not timezone-aware"
    return parsed


def _as_dict(options: Any) -> dict[str, Any]:
    return options if isinstance(options, dict) else options.model_dump()


# ---------------------------------------------------------------- discovery fakes


def _discovering(models: list[Any]) -> Any:
    async def discover(*args: Any) -> list[Any]:
        return [providers.ModelOption(**m) for m in models]
    return discover


def _failing(message: str) -> Any:
    async def discover(*args: Any) -> list[Any]:
        raise RuntimeError(message)
    return discover


def _empty() -> Any:
    async def discover(*args: Any) -> list[Any]:
        return []
    return discover


def _never(calls: list[str], adapter: str) -> Any:
    async def discover(*args: Any) -> list[Any]:
        calls.append(adapter)
        await asyncio.Event().wait()
        return []
    return discover


class FakeStore:
    """Stands for the database of provider lists."""

    def __init__(self, lists: dict[str, dict[str, Any]] | None = None) -> None:
        self.lists = lists or {}
        self.saved: list[tuple[str, dict[str, Any], datetime]] = []

    async def get_provider_lists(self) -> dict[str, dict[str, Any]]:
        return {k: dict(v) for k, v in self.lists.items()}

    async def save_provider_list(self, adapter: str, options: dict[str, Any],
                                 discovered_at: datetime) -> None:
        self.saved.append((adapter, _as_dict(options), discovered_at))


def _install_store(monkeypatch: pytest.MonkeyPatch, store: FakeStore) -> None:
    patch_everywhere(monkeypatch, [settings_storage, providers, settings_route],
                     "get_provider_lists", store.get_provider_lists)
    patch_everywhere(monkeypatch, [settings_storage, providers, settings_route],
                     "save_provider_list", store.save_provider_list)


def _install_discoveries(monkeypatch: pytest.MonkeyPatch, discoveries: dict[str, Any]) -> None:
    for adapter, discover in discoveries.items():
        monkeypatch.setitem(providers.PROVIDERS, adapter, (f"{adapter} label", discover))


# ---------------------------------------------------------------- refresh_provider_options


class TestRefreshStoresSuccessfulDiscoveries:
    async def test_each_successful_discovery_is_saved_with_the_time_of_discovery(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # requirement: FR-307
        store = FakeStore()
        _install_store(monkeypatch, store)
        _install_discoveries(monkeypatch, {
            "pi": _discovering([_model("pi-1", "Pi 1"), _model("pi-2", "Pi 2")]),
            "claude": _discovering([_model("claude-1", "Claude 1")]),
        })

        before = datetime.now(timezone.utc)
        result = await asyncio.wait_for(
            providers.refresh_provider_options(["pi", "claude"]), timeout=10)
        after = datetime.now(timezone.utc)

        saved = {adapter: (options, at) for adapter, options, at in store.saved}
        assert sorted(saved) == ["claude", "pi"]
        assert _ids(saved["pi"][0]["models"]) == ["pi-1", "pi-2"]
        assert _ids(saved["claude"][0]["models"]) == ["claude-1"]
        for adapter in ("pi", "claude"):
            at = _instant(saved[adapter][1])
            assert before - timedelta(seconds=1) <= at <= after + timedelta(seconds=1)
            assert result[adapter].refreshed_at is not None
            refreshed_at = result[adapter].refreshed_at
            assert refreshed_at is not None
            assert abs(_instant(refreshed_at) - at) < timedelta(seconds=1)
        assert _ids(result["pi"].models) == ["pi-1", "pi-2"]
        assert result["pi"].error is None

    async def test_a_failing_adapter_saves_nothing_while_the_others_are_saved(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # requirement: FR-307, FR-309
        store = FakeStore()
        _install_store(monkeypatch, store)
        _install_discoveries(monkeypatch, {
            "pi": _failing("pi is down"),
            "claude": _discovering([_model("claude-1", "Claude 1")]),
        })

        result = await asyncio.wait_for(
            providers.refresh_provider_options(["pi", "claude"]), timeout=10)

        assert [adapter for adapter, _, _ in store.saved] == ["claude"]
        assert isinstance(result["pi"].error, str) and result["pi"].error
        assert result["pi"].models == []
        assert result["pi"].refreshed_at is None


class TestFailedRefreshKeepsTheStoredList:
    async def test_a_discovery_that_raises_returns_the_stored_list_with_the_error(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # requirement: FR-309
        stored_at = datetime.now(timezone.utc) - timedelta(hours=3)
        store = FakeStore({"pi": _stored("Pi", ["old-1", "old-2"], stored_at)})
        _install_store(monkeypatch, store)
        _install_discoveries(monkeypatch, {"pi": _failing("provider unreachable")})

        result = await asyncio.wait_for(providers.refresh_provider_options(["pi"]), timeout=10)

        pi = result["pi"]
        assert _ids(pi.models) == ["old-1", "old-2"]
        assert isinstance(pi.error, str) and pi.error
        assert pi.refreshed_at is not None
        assert abs(_instant(pi.refreshed_at) - stored_at) < timedelta(seconds=1)
        assert store.saved == []

    async def test_a_discovery_that_finds_no_model_keeps_the_stored_list_and_saves_nothing(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # requirement: FR-309
        stored_at = datetime.now(timezone.utc) - timedelta(hours=3)
        store = FakeStore({"pi": _stored("Pi", ["old-1"], stored_at)})
        _install_store(monkeypatch, store)
        _install_discoveries(monkeypatch, {"pi": _empty()})

        result = await asyncio.wait_for(providers.refresh_provider_options(["pi"]), timeout=10)

        assert _ids(result["pi"].models) == ["old-1"]
        kept_at = result["pi"].refreshed_at
        assert kept_at is not None
        assert abs(_instant(kept_at) - stored_at) < timedelta(seconds=1)
        assert store.saved == []

    async def test_a_failure_with_no_stored_list_gives_no_models_and_no_time(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # requirement: FR-309
        store = FakeStore()
        _install_store(monkeypatch, store)
        _install_discoveries(monkeypatch, {"claude": _failing("no login")})

        result = await asyncio.wait_for(providers.refresh_provider_options(["claude"]), timeout=10)

        assert result["claude"].models == []
        assert isinstance(result["claude"].error, str) and result["claude"].error
        assert result["claude"].refreshed_at is None
        assert store.saved == []


# ---------------------------------------------------------------- lists_max_age_seconds


class TestMaximumAgeOfStoredLists:
    def test_a_number_in_the_variable_is_the_maximum_age(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # requirement: TR-21
        monkeypatch.setenv(providers.MAX_AGE_ENV, "120")
        assert providers.lists_max_age_seconds() == 120
        monkeypatch.setenv(providers.MAX_AGE_ENV, "7200")
        assert providers.lists_max_age_seconds() == 7200


# ---------------------------------------------------------------- read_settings


def _workflow_settings() -> WorkflowSettings:
    return WorkflowSettings.model_validate({"workflows": {
        t: {"adapter": "pi", "model": "pi-a", "thinking_level": "default",
            "compaction_tokens": 48000}
        for t in WORKFLOW_TYPES
    }})


def _install_settings_collaborators(monkeypatch: pytest.MonkeyPatch) -> None:
    async def get_user_by_id(user_id: int) -> dict[str, Any]:
        return {"id": user_id, "is_admin": user_id == 1}

    async def get_permissions(user_id: int) -> list[str]:
        return []

    async def get_stored_endpoint() -> None:
        return None

    async def get_settings() -> WorkflowSettings:
        return _workflow_settings()

    async def get_agent_settings() -> AgentSettings:
        return AgentSettings(contract_embed_chars=32000, agents_md_chars=32000)

    async def get_stored() -> None:
        return None

    patch_everywhere(monkeypatch, [auth_storage, settings_route], "get_user_by_id", get_user_by_id)
    patch_everywhere(monkeypatch, [auth_storage, settings_route], "get_permissions", get_permissions)
    patch_everywhere(monkeypatch, [endpoint_module, settings_route],
                     "get_stored_endpoint", get_stored_endpoint)
    patch_everywhere(monkeypatch, [settings_storage, settings_route], "get_settings", get_settings)
    patch_everywhere(monkeypatch, [settings_storage, settings_route],
                     "get_agent_settings", get_agent_settings)
    patch_everywhere(monkeypatch, [build_cache, settings_route], "get_stored", get_stored)


def _install_hanging_discovery(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every provider's discovery, and get_provider_options, never finish; the calls are recorded."""
    calls: list[str] = []
    for adapter in ("pi", "openai", "claude"):
        monkeypatch.setitem(providers.PROVIDERS, adapter, (f"{adapter} label", _never(calls, adapter)))

    async def hanging_options(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append("get_provider_options")
        await asyncio.Event().wait()
        return {}

    patch_everywhere(monkeypatch, [providers, settings_route],
                     "get_provider_options", hanging_options)
    return calls


async def _read(user_id: int = 1) -> dict[str, Any]:
    try:
        return await asyncio.wait_for(settings_route.read_settings(user={"id": user_id}), timeout=5)
    except asyncio.TimeoutError:
        pytest.fail("timed out: GET /settings waited for a provider's discovery")
    raise AssertionError("unreachable")


class TestReadSettingsAnswersFromTheDatabase:
    async def test_fresh_stored_lists_are_returned_and_no_discovery_is_called(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # requirement: TR-22, NFR-19, FR-307
        young = datetime.now(timezone.utc) - timedelta(minutes=5)
        store = FakeStore({
            "pi": _stored("Pi", ["pi-a", "pi-b"], young),
            "claude": _stored("Claude", ["claude-a"], young),
        })
        _install_store(monkeypatch, store)
        _install_settings_collaborators(monkeypatch)
        calls = _install_hanging_discovery(monkeypatch)

        answer = await _read()

        assert calls == []
        assert _ids(answer["providers"]["pi"]["models"]) == ["pi-a", "pi-b"]
        assert _ids(answer["providers"]["claude"]["models"]) == ["claude-a"]
        assert abs(_instant(answer["providers"]["pi"]["refreshed_at"]) - young) < timedelta(seconds=1)
        assert set(answer["workflows"]) == set(WORKFLOW_TYPES)
        assert "openai" not in answer["providers"]

    async def test_stale_and_missing_lists_do_not_make_it_wait_either(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # requirement: NFR-19, FR-307
        old = datetime.now(timezone.utc) - timedelta(days=2)
        store = FakeStore({"pi": _stored("Pi", ["pi-a"], old)})
        _install_store(monkeypatch, store)
        _install_settings_collaborators(monkeypatch)
        calls = _install_hanging_discovery(monkeypatch)

        answer = await _read()

        assert calls == []
        # The stale list is shown as stored; the adapter with no list is listed empty.
        assert _ids(answer["providers"]["pi"]["models"]) == ["pi-a"]
        assert abs(_instant(answer["providers"]["pi"]["refreshed_at"]) - old) < timedelta(seconds=1)
        claude = answer["providers"]["claude"]
        assert claude["models"] == []
        assert claude["refreshed_at"] is None
        assert claude["error"] is None
        assert store.saved == []

    async def test_each_provider_is_flagged_stale_by_the_maximum_age(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # requirement: TR-21, FR-307, FR-304
        now = datetime.now(timezone.utc)
        store = FakeStore({
            "pi": _stored("Pi", ["pi-a"], now - timedelta(minutes=5)),
            "claude": _stored("Claude", ["claude-a"], now - timedelta(minutes=20)),
        })
        _install_store(monkeypatch, store)
        _install_settings_collaborators(monkeypatch)
        _install_hanging_discovery(monkeypatch)
        monkeypatch.setenv(providers.MAX_AGE_ENV, "900")

        answer = await _read()

        # Maximum age 15 minutes: the 5-minute-old list is current, the 20-minute-old one is stale.
        assert answer["providers"]["pi"]["stale"] is False
        assert answer["providers"]["claude"]["stale"] is True

    async def test_a_provider_without_a_stored_list_is_flagged_stale(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # requirement: FR-308, FR-304
        store = FakeStore({"pi": _stored("Pi", ["pi-a"], datetime.now(timezone.utc))})
        _install_store(monkeypatch, store)
        _install_settings_collaborators(monkeypatch)
        _install_hanging_discovery(monkeypatch)

        answer = await _read()

        assert answer["providers"]["pi"]["stale"] is False
        assert answer["providers"]["claude"]["models"] == []
        assert answer["providers"]["claude"]["stale"] is True
