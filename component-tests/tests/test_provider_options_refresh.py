"""Provider model lists are stored when discovered and kept when a refresh fails.

Seam: app.settings.providers (refresh_provider_options, provider_options_max_age_seconds,
PROVIDERS, ProviderOptions, ModelOption).
Faked collaborators: the PROVIDERS entries (live discovery) and app.settings.storage
(get_stored_provider_options, save_provider_options).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.settings.providers import provider_options_max_age_seconds, refresh_provider_options

from settings_fakes import (
    FakeStore, failing, fixed, install_discovery, install_storage, model, options_dict,
    stored_entry,
)

STORED_AT = datetime(2026, 12, 1, 11, 0, tzinfo=timezone.utc)

PI_FRESH = [model("pi-fresh-a", ["default", "high"], 200000), model("pi-fresh-b", ["default"])]
CLAUDE_FRESH = [model("claude-fresh", ["default", "xhigh"])]
PI_STORED = [model("pi-stored-model", ["default", "high"], 100000)]


def dumps(models: list) -> list[dict]:  # type: ignore[type-arg]
    return [item.model_dump() for item in models]


class TestRefreshStoresSuccessfulLists:
    async def test_each_successful_discovery_is_saved_with_a_timezone_aware_time(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        # requirement: FR-307
        store = FakeStore()
        install_storage(monkeypatch, store)
        install_discovery(monkeypatch, {"pi": fixed(PI_FRESH), "claude": fixed(CLAUDE_FRESH)})

        before = datetime.now(timezone.utc)
        result = await refresh_provider_options()
        after = datetime.now(timezone.utc)

        saved = {adapter: (options, at) for adapter, options, at in store.saved_lists}
        assert sorted(saved) == ["claude", "pi"], f"saved lists of {sorted(saved)}"
        assert saved["pi"][0]["models"] == dumps(PI_FRESH)
        assert saved["claude"][0]["models"] == dumps(CLAUDE_FRESH)
        assert saved["pi"][0]["label"] == "Pi"
        for adapter, (_, at) in saved.items():
            assert at.tzinfo is not None and at.utcoffset() is not None, (
                f"the time saved for {adapter} is not timezone-aware: {at!r}")
            assert before - timedelta(seconds=1) <= at <= after + timedelta(seconds=1), (
                f"the time saved for {adapter} is not the time of the discovery: {at!r}")

        assert dumps(result["pi"].models) == dumps(PI_FRESH)
        assert dumps(result["claude"].models) == dumps(CLAUDE_FRESH)
        assert result["pi"].error is None and result["claude"].error is None


class TestFailedRefreshKeepsTheStoredList:
    async def test_a_failed_discovery_saves_nothing_and_returns_the_stored_list_with_the_error(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        # requirement: FR-309
        store = FakeStore({"pi": stored_entry("pi", PI_STORED, STORED_AT)})
        install_storage(monkeypatch, store)
        install_discovery(monkeypatch, {"pi": failing("pi cannot be reached"),
                                        "claude": fixed(CLAUDE_FRESH)})

        result = await refresh_provider_options()

        assert [adapter for adapter, _, _ in store.saved_lists] == ["claude"], (
            "only the provider that succeeded may be saved, saved: "
            f"{[adapter for adapter, _, _ in store.saved_lists]}")
        assert store.stored["pi"] == stored_entry("pi", PI_STORED, STORED_AT)
        assert dumps(result["pi"].models) == dumps(PI_STORED), (
            "the stored entries are not marked or removed because of the failure")
        assert result["pi"].error, "the failure is reported as the provider's error"
        assert dumps(result["claude"].models) == dumps(CLAUDE_FRESH)
        assert result["claude"].error is None

    async def test_a_discovery_that_times_out_keeps_the_stored_list(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        # requirement: FR-309
        store = FakeStore({"pi": stored_entry("pi", PI_STORED, STORED_AT)})
        install_storage(monkeypatch, store)

        async def times_out(*args: object, **kwargs: object) -> list:  # type: ignore[type-arg]
            raise TimeoutError("pi discovery timed out")

        install_discovery(monkeypatch, {"pi": times_out, "claude": fixed(CLAUDE_FRESH)})

        result = await refresh_provider_options()

        assert "pi" not in [adapter for adapter, _, _ in store.saved_lists]
        assert dumps(result["pi"].models) == dumps(PI_STORED)
        assert result["pi"].error, "the timeout is reported as the provider's error"

    async def test_a_discovery_that_finds_no_models_keeps_the_stored_list(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        # requirement: FR-309
        store = FakeStore({"pi": stored_entry("pi", PI_STORED, STORED_AT)})
        install_storage(monkeypatch, store)
        install_discovery(monkeypatch, {"pi": fixed([]), "claude": fixed(CLAUDE_FRESH)})

        result = await refresh_provider_options()

        assert "pi" not in [adapter for adapter, _, _ in store.saved_lists], (
            "an empty list must not replace the stored one")
        assert store.stored["pi"]["options"] == options_dict("pi", PI_STORED)
        assert dumps(result["pi"].models) == dumps(PI_STORED)
        assert result["pi"].error, "an empty discovery is reported as the provider's error"

    async def test_a_failed_first_discovery_returns_no_models_with_the_error(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        # requirement: FR-309
        store = FakeStore()
        install_storage(monkeypatch, store)
        install_discovery(monkeypatch, {"pi": failing("pi is down"),
                                        "claude": fixed(CLAUDE_FRESH)})

        result = await refresh_provider_options()

        assert "pi" not in [adapter for adapter, _, _ in store.saved_lists]
        assert result["pi"].models == []
        assert result["pi"].error, "the failure is reported as the provider's error"


class TestMaximumAgeOfStoredLists:
    def test_it_is_one_hour_when_the_variable_is_not_set(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        # requirement: TR-21
        monkeypatch.delenv("PROVIDER_OPTIONS_MAX_AGE_SECONDS", raising=False)

        assert provider_options_max_age_seconds() == 3600.0

    def test_it_is_one_hour_when_the_variable_is_empty(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        # requirement: TR-21
        monkeypatch.setenv("PROVIDER_OPTIONS_MAX_AGE_SECONDS", "")

        assert provider_options_max_age_seconds() == 3600.0

    def test_it_is_the_value_of_the_variable_read_at_each_call(
            self, monkeypatch: pytest.MonkeyPatch) -> None:
        # requirement: TR-21
        monkeypatch.setenv("PROVIDER_OPTIONS_MAX_AGE_SECONDS", "90")
        assert provider_options_max_age_seconds() == 90.0

        monkeypatch.setenv("PROVIDER_OPTIONS_MAX_AGE_SECONDS", "7200.5")
        assert provider_options_max_age_seconds() == 7200.5
