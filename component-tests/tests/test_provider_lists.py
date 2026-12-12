"""Provider model lists are stored in the database with their discovery time.

Seam: app.settings.providers (refresh_provider_options, lists_max_age_seconds, MAX_AGE_ENV,
DEFAULT_MAX_AGE_SECONDS, PROVIDERS, ProviderOptions, ModelOption).

The collaborators faked are the discovery functions of the PROVIDERS entries and the two
storage functions (save_provider_list, get_provider_lists); no database is reached.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from app.settings import providers, storage
from helpers import bounded, patch_everywhere

ENV_NAME = "PROVIDER_LISTS_MAX_AGE_SECONDS"
STALE_AT = "2026-01-01T00:00:00+00:00"


def _model(model_id: str) -> providers.ModelOption:
    return providers.ModelOption(id=model_id, label=model_id.upper(), thinking_levels=["default", "high"])


class Saved:
    """Records the save_provider_list calls and answers get_provider_lists from `stored`."""

    def __init__(self, stored: dict[str, dict[str, Any]] | None = None) -> None:
        self.stored = stored or {}
        self.saves: list[tuple[str, dict[str, Any], datetime]] = []

    async def save_provider_list(self, adapter: str, options: dict[str, Any], discovered_at: datetime) -> None:
        self.saves.append((adapter, options, discovered_at))

    async def get_provider_lists(self) -> dict[str, dict[str, Any]]:
        return self.stored


def _install_storage(monkeypatch: pytest.MonkeyPatch, saved: Saved) -> None:
    modules = [providers, storage]
    patch_everywhere(monkeypatch, modules, "save_provider_list", saved.save_provider_list)
    patch_everywhere(monkeypatch, modules, "get_provider_lists", saved.get_provider_lists)


def _install_discovery(monkeypatch: pytest.MonkeyPatch, results: dict[str, Any]) -> None:
    """Replace the PROVIDERS entries: a list is returned as the discovery, an exception is raised."""
    for adapter, outcome in results.items():
        async def discover(*_args: Any, _outcome: Any = outcome) -> list[providers.ModelOption]:
            if isinstance(_outcome, Exception):
                raise _outcome
            return _outcome
        monkeypatch.setitem(providers.PROVIDERS, adapter, (adapter.title(), discover))


class TestRefreshStoresLists:
    async def test_each_successful_discovery_is_saved_with_a_time_close_to_now(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # requirement: FR-307
        saved = Saved()
        _install_storage(monkeypatch, saved)
        _install_discovery(monkeypatch, {"pi": [_model("pi-a"), _model("pi-b")], "claude": [_model("sonnet")]})

        before = datetime.now(timezone.utc)
        result = await bounded(
            providers.refresh_provider_options(["pi", "claude"]), "the refresh did not answer")
        after = datetime.now(timezone.utc)

        by_adapter = {adapter: (options, at) for adapter, options, at in saved.saves}
        assert sorted(by_adapter) == ["claude", "pi"]
        assert [m["id"] for m in by_adapter["pi"][0]["models"]] == ["pi-a", "pi-b"]
        assert [m["id"] for m in by_adapter["claude"][0]["models"]] == ["sonnet"]
        for _options, at in by_adapter.values():
            assert at.tzinfo is not None
            assert before - timedelta(seconds=1) <= at <= after + timedelta(seconds=1)

        assert sorted(result) == ["claude", "pi"]
        for adapter in ("pi", "claude"):
            refreshed_at = result[adapter].refreshed_at
            assert refreshed_at is not None
            shown = datetime.fromisoformat(refreshed_at)
            assert before - timedelta(seconds=1) <= shown <= after + timedelta(seconds=1)
            assert result[adapter].error is None
        assert [m.id for m in result["pi"].models] == ["pi-a", "pi-b"]


class TestFailedRefreshKeepsStoredList:
    async def test_a_failing_provider_returns_its_stored_list_with_the_error_and_saves_nothing(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # requirement: FR-309
        stored = {"pi": {
            "label": "Pi", "error": None, "hint": None, "refreshed_at": STALE_AT,
            "models": [{"id": "old-model", "label": "Old", "thinking_levels": ["default"],
                        "context_window": None}],
        }}
        saved = Saved(stored)
        _install_storage(monkeypatch, saved)
        _install_discovery(monkeypatch, {"pi": RuntimeError("pi is down"), "claude": [_model("sonnet")]})

        result = await bounded(
            providers.refresh_provider_options(["pi", "claude"]), "the refresh did not answer")

        assert [m.id for m in result["pi"].models] == ["old-model"]
        assert result["pi"].error is not None and "pi is down" in result["pi"].error
        assert result["pi"].refreshed_at is not None
        assert datetime.fromisoformat(result["pi"].refreshed_at) == datetime.fromisoformat(STALE_AT)
        # the other provider's success is stored; the failing one's list is left alone
        assert [adapter for adapter, _o, _t in saved.saves] == ["claude"]

    async def test_a_failing_provider_with_no_stored_list_has_no_models_and_no_time(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # requirement: FR-309
        saved = Saved()
        _install_storage(monkeypatch, saved)
        _install_discovery(monkeypatch, {"pi": RuntimeError("pi is down")})

        result = await bounded(providers.refresh_provider_options(["pi"]), "the refresh did not answer")

        assert result["pi"].models == []
        assert result["pi"].error is not None and "pi is down" in result["pi"].error
        assert result["pi"].refreshed_at is None
        assert saved.saves == []


class TestMaxAge:
    def test_one_hour_when_the_variable_is_not_set(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # requirement: TR-21
        monkeypatch.delenv(ENV_NAME, raising=False)
        assert providers.lists_max_age_seconds() == 3600

    def test_the_variable_gives_the_age_in_seconds(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # requirement: TR-21
        monkeypatch.setenv(ENV_NAME, "120")
        assert providers.lists_max_age_seconds() == 120

    def test_an_invalid_value_gives_one_hour(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # requirement: TR-21
        monkeypatch.setenv(ENV_NAME, "soon")
        assert providers.lists_max_age_seconds() == 3600

    def test_the_variable_is_read_at_each_call(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # requirement: TR-21
        monkeypatch.setenv(ENV_NAME, "30")
        assert providers.lists_max_age_seconds() == 30
        monkeypatch.setenv(ENV_NAME, "45")
        assert providers.lists_max_age_seconds() == 45

    def test_the_stubbed_name_and_default(self) -> None:
        # requirement: TR-21
        assert providers.MAX_AGE_ENV == ENV_NAME
        assert providers.DEFAULT_MAX_AGE_SECONDS == 3600
