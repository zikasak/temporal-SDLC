import logging
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, ValidationError

from app.api.errors import http_error, validation_detail
from app.api.routes.auth import require_user
from app.auth import permissions as permission_catalog
from app.auth import storage as auth_storage
from app.settings import build_cache
from app.settings import endpoint as endpoints
from app.settings import storage
from app.settings.endpoint import EndpointError, OpenAIEndpoint, OpenAIEndpointInput
from app.settings.models import WORKFLOW_LABELS, Adapter, AgentSettings, WorkflowSettings
from app.settings.providers import (
    PROVIDERS, ProviderOptions, get_provider_options, lists_max_age_seconds,
    refresh_provider_options,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix='/settings')


class SettingsUpdate(WorkflowSettings):
    """The body of PUT /settings: every workflow type's settings and, optionally, the
    OpenAI endpoint (an object saves it, null removes it, absent leaves it)."""

    model_config = ConfigDict(extra='forbid')

    openai_endpoint: OpenAIEndpointInput | None = None
    # Absent leaves the saved agent settings unchanged.
    agent: AgentSettings | None = None


class _Conflict(Exception):
    def __init__(self, body: dict[str, Any]) -> None:
        super().__init__(body['detail'])
        self.body = body


def _error(exc: Exception) -> HTTPException:
    if isinstance(exc, EndpointError):
        return HTTPException(status_code=exc.status_code, detail=exc.detail)
    return http_error(exc)


async def _effective_permissions(user: dict) -> list[str]:
    # By the database rather than the token's own claim, like the account administration:
    # administrators have every permission, others only the granted ones.
    row = await auth_storage.get_user_by_id(user['id'])
    if row is None:
        return []
    granted = await auth_storage.get_permissions(row['id']) if not row.get('is_admin') else []
    return permission_catalog.effective_permissions(bool(row.get('is_admin')), granted)


async def _has_permission(user: dict, permission: str) -> bool:
    return permission in await _effective_permissions(user)


def _view(settings: WorkflowSettings, agent: AgentSettings,
          providers: dict[str, ProviderOptions],
          stored: endpoints.StoredEndpoint | None, permissions,
          registry: build_cache.StoredRegistry | None = None) -> dict[str, Any]:
    view = {**settings.model_dump(), 'agent': agent.model_dump(),
            'workflow_labels': WORKFLOW_LABELS,
            'providers': {adapter: options.model_dump() for adapter, options in providers.items()},
            # The endpoint's key state is shown only to those who may change it.
            'openai_endpoint': endpoints.view(
                stored, admin='settings.change_endpoint' in permissions)}
    if 'settings.change_build_cache' in permissions:
        # The registry, never its password, only to those who may change it.
        view['build_cache'] = build_cache.view(registry)
    return view


def _validation_error(exc: ValidationError) -> HTTPException:
    # Without the inputs: they could hold the API key.
    return HTTPException(status_code=422, detail=validation_detail(
        [{**error, 'loc': ('body', *error['loc'])} for error in exc.errors()]))


async def _stored_providers(stored: endpoints.StoredEndpoint | None,
                            ) -> tuple[OpenAIEndpoint | None, dict[str, ProviderOptions]]:
    """The saved endpoint with its key decrypted, and the provider options it offers.

    A saved key that can no longer be decrypted does not fail the whole response: the
    openai provider then reports it as its error, so the administrator can still load
    the Settings page and enter the key again."""
    try:
        endpoint = endpoints.resolve(stored)
    except EndpointError as exc:
        assert stored is not None
        providers = await get_provider_options(endpoint=None)
        providers['openai'] = ProviderOptions(label=stored.display_name or endpoints.DEFAULT_LABEL,
                                              error=exc.detail)
        return None, providers
    return endpoint, await get_provider_options(endpoint=endpoint)


def _is_stale(refreshed_at: Any, max_age: float) -> bool:
    """Whether a stored list is missing (no discovery time) or older than the maximum age."""
    if not refreshed_at:
        return True
    try:
        stored = datetime.fromisoformat(str(refreshed_at))
    except ValueError:
        return True
    if stored.tzinfo is None:
        stored = stored.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - stored).total_seconds() > max_age


async def _settings_view(user: dict, refresh: bool) -> dict[str, Any]:
    """The settings view with the providers from the database, or, with `refresh`, from a
    discovery made at once (stored when it succeeds). Each provider carries `stale`: its
    stored list is missing or older than the maximum age."""
    try:
        permissions = await _effective_permissions(user)
        stored = await endpoints.get_stored_endpoint()
        settings = await storage.get_settings()
        agent = await storage.get_agent_settings()
        providers = await _refreshed_providers() if refresh else await _database_providers(stored)
        registry = await build_cache.get_stored() \
            if 'settings.change_build_cache' in permissions else None
        view = _view(settings, agent, providers, stored, permissions, registry)
        max_age = lists_max_age_seconds()
        view['provider_max_age_seconds'] = max_age
        for entry in view['providers'].values():
            entry['stale'] = _is_stale(entry.get('refreshed_at'), max_age)
        return view
    except Exception as exc:
        raise _error(exc) from exc


async def read_settings(user: dict = Depends(require_user)):
    """The settings with the provider lists from the database; never a live discovery."""
    return await _settings_view(user, False)


@router.get('')
async def read_settings_route(refresh: bool = False, user: dict = Depends(require_user)):
    """GET /settings; with `refresh=true` the provider lists are discovered at once,
    stored when they succeed, and answered."""
    return await _settings_view(user, refresh)


async def _refreshed_providers() -> dict[str, ProviderOptions]:
    """A discovery of every provider's models at once, stored when it succeeds. A saved
    key that cannot be decrypted is reported on the openai entry."""
    try:
        endpoint = await endpoints.get_openai_endpoint()
    except EndpointError as endpoint_error:
        stored = await endpoints.get_stored_endpoint()
        assert stored is not None
        providers = await refresh_provider_options(endpoint=None)
        label = stored.display_name or endpoints.DEFAULT_LABEL
        # Keep the stored openai list (models and discovery time) with the error.
        entry = (await storage.get_provider_lists()).get('openai')
        if entry is None:
            providers['openai'] = ProviderOptions(label=label, error=endpoint_error.detail)
        else:
            providers['openai'] = ProviderOptions.model_validate(
                {**entry, 'label': label, 'error': endpoint_error.detail})
        return providers
    return await refresh_provider_options(endpoint=endpoint)


async def _database_providers(stored: endpoints.StoredEndpoint | None) -> dict[str, ProviderOptions]:
    """The stored model list of each adapter; never a live discovery. An adapter with no
    stored list is listed with its label and no models. The openai adapter only while an
    OpenAI endpoint is saved."""
    lists = await storage.get_provider_lists()
    providers: dict[str, ProviderOptions] = {}
    for adapter, (label, _) in PROVIDERS.items():
        if adapter == 'openai':
            if stored is None:
                continue
            label = stored.display_name or endpoints.DEFAULT_LABEL
        entry = lists.get(adapter)
        if entry is None:
            providers[adapter] = ProviderOptions(label=label)
        else:
            providers[adapter] = ProviderOptions.model_validate(
                {**entry, 'label': label if adapter == 'openai' else entry.get('label') or label})
    return providers


async def _save_build_cache(section: build_cache.BuildCacheInput | None, user: dict):
    try:
        if not await _has_permission(user, 'settings.change_build_cache'):
            raise HTTPException(status_code=403, detail=(
                "You do not have the 'settings.change_build_cache' permission. "
                'Ask an administrator to grant it.'))
        saved = await build_cache.save(section)
        logger.info('Removed the build cache registry' if saved is None
                    else 'Saved the build cache registry')
        return build_cache.view(saved)
    except Exception as exc:
        raise _error(exc) from exc


@router.put('/build-cache')
async def update_build_cache(body: Any = Body(...), user: dict = Depends(require_user)):
    """Save the build cache registry; settings.change_build_cache only. Returns the build_cache section
    as GET /settings shows it."""
    try:
        section = build_cache.BuildCacheInput.model_validate(body)
    except ValidationError as exc:
        raise _validation_error(exc) from None
    return await _save_build_cache(section, user)


@router.delete('/build-cache')
async def remove_build_cache(user: dict = Depends(require_user)):
    """Remove the build cache registry: agents then build without a shared cache."""
    return await _save_build_cache(None, user)


@router.get('/providers')
async def read_providers():
    try:
        return await _refreshed_providers()
    except Exception as exc:
        raise _error(exc) from exc


async def _store_openai_list(endpoint: OpenAIEndpoint | None,
                             providers: dict[str, ProviderOptions]) -> dict[str, ProviderOptions]:
    """After the endpoint was saved: store the successful discovery of its models, with the
    time, as the openai list; with the endpoint removed or no usable discovery, clear the
    stored openai list so that GET /settings reports it as missing."""
    if endpoint is None:
        # Removed: GET /settings lists no openai provider without a saved endpoint, and a
        # new endpoint's save replaces or clears the stored list, so none is left stale.
        return providers
    options = providers.get('openai')
    try:
        if endpoint is not None and options is not None and not options.error and options.models:
            now = datetime.now(timezone.utc)
            options = options.model_copy(update={'refreshed_at': now.isoformat()})
            await storage.save_provider_list(
                'openai', options.model_dump(exclude={'refreshed_at'}), now)
            return {**providers, 'openai': options}
        await storage.delete_provider_list('openai')
    except Exception:
        logger.warning('Could not update the stored openai model list', exc_info=True)
    return providers


async def _endpoint_change(section: OpenAIEndpointInput | None,
                           stored: endpoints.StoredEndpoint | None,
                           ) -> tuple[OpenAIEndpoint | None, bytes | None]:
    """The endpoint the request saves, checked when its base URL or key changes, and its
    key encrypted for storage."""
    if section is None:
        return None, None
    if section.api_key is None:
        if stored is None or section.base_url != stored.base_url:
            raise EndpointError(422, 'Enter the API key for the new base URL, or save an '
                                'empty API key to use the endpoint without one.')
        # Only a request that keeps the saved key reads it.
        current = endpoints.resolve(stored)
        assert current is not None
        endpoint = OpenAIEndpoint(base_url=section.base_url, api_key=current.api_key,
                                  display_name=section.display_name)
        # The display name alone changed: saved without a check, the key as it is.
        return endpoint, stored.encrypted_api_key
    endpoint = OpenAIEndpoint(base_url=section.base_url, api_key=section.api_key,
                              display_name=section.display_name)
    # Fails before the check when the key could not be stored.
    encrypted = endpoints.encrypt_api_key(section.api_key) if section.api_key else None
    await endpoints.check_endpoint(endpoint)
    return endpoint, encrypted


@router.put('', responses={409: {'description': 'Removal blocked by workflow types using openai'}})
async def update_settings(body: Any = Body(...), user: dict = Depends(require_user)):
    try:
        if not isinstance(body, dict):
            raise HTTPException(status_code=422, detail='The body must be a JSON object.')
        changes_endpoint = 'openai_endpoint' in body
        permissions = await _effective_permissions(user)
        if changes_endpoint and 'settings.change_endpoint' not in permissions:
            raise HTTPException(status_code=403, detail=(
                "You do not have the 'settings.change_endpoint' permission. "
                'Ask an administrator to grant it.'))
        try:
            update = SettingsUpdate.model_validate(body)
        except ValidationError as exc:
            raise _validation_error(exc) from None
        if (update.agent is not None and isinstance(body.get('agent'), dict)
                and 'agents_md_chars' not in body['agent']):
            # Omitted, the saved AGENTS.md size limit stays as it is.
            saved_agent = await storage.get_agent_settings()
            update.agent = update.agent.model_copy(
                update={'agents_md_chars': saved_agent.agents_md_chars})
        settings = WorkflowSettings(workflows=update.workflows)
        stored = await endpoints.get_stored_endpoint()
        saved = (await storage.get_settings()).workflows
        # Only an actual change needs settings.change: the endpoint form always
        # resends the saved workflows, so an endpoint-only save must not demand it.
        saved_agent = await storage.get_agent_settings()
        workflows_changed = any(item != saved.get(workflow)
                                for workflow, item in settings.workflows.items())
        if (workflows_changed or (update.agent is not None and update.agent != saved_agent)) \
                and 'settings.change' not in permissions:
            raise HTTPException(status_code=403, detail=(
                "You do not have the 'settings.change' permission. "
                'Ask an administrator to grant it.'))
        if changes_endpoint and update.openai_endpoint is None:
            using = [workflow for workflow in WORKFLOW_LABELS
                     if saved[workflow].adapter == 'openai'
                     or settings.workflows[workflow].adapter == 'openai']
            if using:
                names = ', '.join(using)
                raise _Conflict({'detail': (
                    'The OpenAI endpoint cannot be removed while these workflow types use '
                    f'the openai adapter: {names}. Choose another adapter for them first.'),
                    'workflow_types': using})
        if changes_endpoint:
            endpoint, encrypted = await _endpoint_change(update.openai_endpoint, stored)
            providers = await get_provider_options(endpoint=endpoint)
        else:
            encrypted = None
            endpoint, providers = await _stored_providers(stored)
        for workflow, item in settings.workflows.items():
            if item == saved.get(workflow):
                # Kept as saved: such as the defaults, the saved choices sent along with the
                # OpenAI endpoint, which a catalog change must not make unsavable, or a saved
                # openai choice while no endpoint is set up, whose runs fail until it is.
                continue
            provider = providers.get(item.adapter)
            if provider is None:
                raise HTTPException(status_code=422, detail=(
                    f'{WORKFLOW_LABELS[workflow]}: the openai adapter is not offered until an '
                    'OpenAI endpoint is saved. Choose another adapter, or save the endpoint.'))
            if provider.error:
                raise HTTPException(status_code=503, detail=provider.error)
            model = next((model for model in provider.models if model.id == item.model), None)
            if model is None or item.thinking_level not in model.thinking_levels:
                raise HTTPException(status_code=422, detail=(
                    f'{WORKFLOW_LABELS[workflow]}: the selected model and thinking level '
                    'are no longer available. Refresh provider options and choose again.'))
            # Claude compacts its own context; the others must compact within the window.
            if (item.adapter != 'claude' and model.context_window
                    and item.compaction_tokens > model.context_window):
                raise HTTPException(status_code=422, detail=(
                    f'{WORKFLOW_LABELS[workflow]}: compaction must start within the '
                    f'model\'s context window of {model.context_window} tokens.'))
        agent = update.agent or saved_agent
        if changes_endpoint:
            await storage.save_settings(settings, endpoint, encrypted, update.agent)
            stored = await endpoints.get_stored_endpoint()
            if update.openai_endpoint is None:
                logger.info('Removed the OpenAI endpoint')
            else:
                logger.info('Saved the OpenAI endpoint')
            providers = await _store_openai_list(endpoint, providers)
        else:
            await storage.save_settings(settings, agent=update.agent)
        registry = await build_cache.get_stored() \
            if 'settings.change_build_cache' in permissions else None
        return _view(settings, agent, providers, stored, permissions, registry)
    except _Conflict as exc:
        return JSONResponse(status_code=409, content=exc.body)
    except Exception as exc:
        raise _error(exc) from exc
