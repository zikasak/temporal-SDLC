"""Fakes of the collaborators of the provider-list seams (settings routes, providers).

The seams run as they are; only the collaborators the stubs name are replaced: the
PROVIDERS entries (live discovery), the stored provider lists and settings of
app.settings.storage, the OpenAI endpoint, the build cache and the administrator lookup.
"""
from __future__ import annotations

import sys
from datetime import datetime
from typing import Any, Awaitable, Callable, get_type_hints

import pytest
from pydantic import BaseModel

import app.api.routes.settings as settings_routes
import app.auth.storage as auth_storage
import app.settings.build_cache as build_cache
import app.settings.endpoint as endpoint_module
import app.settings.providers as providers
import app.settings.storage as storage
from app.settings.endpoint import OpenAIEndpoint, StoredEndpoint
from app.settings.models import AgentSettings, ModelSettings, WorkflowSettings
from app.settings.providers import ModelOption, ProviderOptions

ADMIN: dict[str, Any] = {"id": 1, "login": "admin@example.com", "admin": True}

LABELS = {"pi": "Pi", "claude": "Claude", "openai": "OpenAI"}

WORKFLOW_TYPES = [
    "chat", "requirements", "requirements_review", "api_design", "implementation",
    "test_generation", "diagnosis", "documentation", "review", "routing",
]


def model(model_id: str, levels: list[str] | None = None,
          context_window: int | None = None) -> ModelOption:
    return ModelOption(id=model_id, label=f"{model_id} label",
                       thinking_levels=levels if levels is not None else ["default", "high"],
                       context_window=context_window)


def options_dict(adapter: str, models: list[ModelOption]) -> dict[str, Any]:
    """A stored list: ProviderOptions as a dict."""
    return ProviderOptions(label=LABELS[adapter], models=models).model_dump()


def stored_entry(adapter: str, models: list[ModelOption], at: datetime) -> dict[str, Any]:
    return {"options": options_dict(adapter, models), "discovered_at": at}


def workflow_settings(**overrides: ModelSettings) -> WorkflowSettings:
    """Every workflow type on pi with model 'old-model', except the overrides."""
    workflows: dict[Any, ModelSettings] = {
        name: ModelSettings(adapter="pi", model="old-model", thinking_level="default",
                            compaction_tokens=48000)
        for name in WORKFLOW_TYPES}
    workflows.update(overrides)
    return WorkflowSettings(workflows=workflows)


def plain(value: Any) -> Any:
    """A response as plain JSON-like data, whether it is a model, a dict or a list of them."""
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, dict):
        return {key: plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(item) for item in value]
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def instant(value: Any) -> datetime:
    """A time as a datetime, whether the response holds it as one or as ISO 8601 text."""
    return value if isinstance(value, datetime) else datetime.fromisoformat(value)


class Found(list):  # type: ignore[type-arg]
    """What a faked discovery answers: the models found (it also reads as a provider list
    with `label`, `models`, `error` and `hint`)."""

    def __init__(self, label: str, models: list[ModelOption]) -> None:
        super().__init__(models)
        self.label = label
        self.models = list(models)
        self.error: str | None = None
        self.hint: str | None = None


class FakeStore:
    """The stored provider lists and settings, recording what is saved."""

    def __init__(self, stored: dict[str, dict[str, Any]] | None = None,
                 current: WorkflowSettings | None = None) -> None:
        self.stored: dict[str, dict[str, Any]] = dict(stored or {})
        self.current = current or workflow_settings()
        self.saved_lists: list[tuple[str, dict[str, Any], datetime]] = []
        self.saved_settings: list[WorkflowSettings] = []


def replace_everywhere(monkeypatch: pytest.MonkeyPatch, module: Any, name: str,
                       fake: Any) -> None:
    """Replace the function `module.name` where it is defined and in every loaded module
    of the service that imported it by name. The attribute must exist."""
    original = getattr(module, name)
    monkeypatch.setattr(module, name, fake)
    for other in list(sys.modules.values()):
        if other is module or not getattr(other, "__name__", "").startswith("app."):
            continue
        if getattr(other, name, None) is original:
            monkeypatch.setattr(other, name, fake)


def install_storage(monkeypatch: pytest.MonkeyPatch, store: FakeStore,
                    endpoint: OpenAIEndpoint | None = None) -> None:
    """Fake the settings storage, the OpenAI endpoint, the build cache and the
    administrator lookup the seams reach."""

    async def get_stored_provider_options() -> dict[str, dict[str, Any]]:
        return dict(store.stored)

    async def save_provider_options(adapter: str, options: dict[str, Any],
                                    discovered_at: datetime) -> None:
        store.saved_lists.append((adapter, options, discovered_at))
        store.stored[adapter] = {"options": options, "discovered_at": discovered_at}

    async def get_settings() -> WorkflowSettings:
        return store.current

    async def get_agent_settings() -> AgentSettings:
        return AgentSettings(contract_embed_chars=32000, agents_md_chars=32000)

    async def save_settings(settings: WorkflowSettings, *args: Any,
                            **kwargs: Any) -> WorkflowSettings:
        store.saved_settings.append(settings)
        store.current = settings
        return settings

    async def get_stored_endpoint() -> StoredEndpoint | None:
        if endpoint is None:
            return None
        return StoredEndpoint(base_url=endpoint.base_url, encrypted_api_key=None,
                              display_name=endpoint.display_name)

    def resolve(stored: StoredEndpoint | None) -> OpenAIEndpoint | None:
        return endpoint

    async def get_stored_registry() -> None:
        return None

    async def first_user_id() -> int | None:
        return 1

    replace_everywhere(monkeypatch, storage, "get_stored_provider_options",
                       get_stored_provider_options)
    replace_everywhere(monkeypatch, storage, "save_provider_options", save_provider_options)
    replace_everywhere(monkeypatch, storage, "get_settings", get_settings)
    replace_everywhere(monkeypatch, storage, "get_agent_settings", get_agent_settings)
    replace_everywhere(monkeypatch, storage, "save_settings", save_settings)
    replace_everywhere(monkeypatch, endpoint_module, "get_stored_endpoint", get_stored_endpoint)
    replace_everywhere(monkeypatch, endpoint_module, "resolve", resolve)
    replace_everywhere(monkeypatch, build_cache, "get_stored", get_stored_registry)
    replace_everywhere(monkeypatch, auth_storage, "first_user_id", first_user_id)


Behaviour = Callable[..., Awaitable[list[ModelOption]]]


def install_discovery(monkeypatch: pytest.MonkeyPatch,
                      behaviours: dict[str, Behaviour]) -> list[str]:
    """Replace the PROVIDERS entries of every adapter by a faked discovery and return the
    list of adapters whose discovery ran. An adapter without a behaviour fails when
    discovered. The openai discovery is given the endpoint, as the stub says."""
    calls: list[str] = []

    for adapter, label in LABELS.items():
        behaviour = behaviours.get(adapter)

        async def discover(*args: Any, _adapter: str = adapter, _behaviour: Any = behaviour,
                           **kwargs: Any) -> Found:
            calls.append(_adapter)
            if _behaviour is None:
                raise AssertionError(f"the discovery of {_adapter} must not run")
            return Found(LABELS[_adapter], await _behaviour(*args, **kwargs))

        monkeypatch.setitem(providers.PROVIDERS, adapter, (label, discover))
    return calls


def fixed(models: list[ModelOption]) -> Behaviour:
    async def discover(*args: Any, **kwargs: Any) -> list[ModelOption]:
        return models
    return discover


def failing(message: str) -> Behaviour:
    async def discover(*args: Any, **kwargs: Any) -> list[ModelOption]:
        raise RuntimeError(message)
    return discover


def put_body(settings: WorkflowSettings) -> Any:
    """The body of a PUT /settings with only the workflow settings (no OpenAI endpoint,
    agent or other section), in the model the route declares for its body."""
    data = {"workflows": {name: item.model_dump() for name, item in settings.workflows.items()}}
    try:
        hint = get_type_hints(settings_routes.update_settings).get("body")
    except Exception:
        hint = None
    if isinstance(hint, type) and issubclass(hint, BaseModel):
        return hint.model_validate(data)
    return WorkflowSettings.model_validate(data)
