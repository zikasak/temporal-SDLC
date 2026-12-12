import logging
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, ValidationError

from app.api.errors import http_error, validation_detail
from app.api.routes.auth import require_user
from app.auth import storage as auth_storage
from app.settings import build_cache
from app.settings import endpoint as endpoints
from app.settings import provider_lists, storage
from app.settings.endpoint import EndpointError, OpenAIEndpoint, OpenAIEndpointInput
from app.settings.models import WORKFLOW_LABELS, Adapter, AgentSettings, WorkflowSettings
from app.settings.providers import ProviderOptions, get_provider_options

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


async def _is_admin(user: dict) -> bool:
    # By the database rather than the token's own claim, like the account administration.
    return user['id'] == await auth_storage.first_user_id()


def _view(settings: WorkflowSettings, agent: AgentSettings,
          providers: dict[str, ProviderOptions],
          stored: endpoints.StoredEndpoint | None, admin: bool,
          registry: build_cache.StoredRegistry | None = None) -> dict[str, Any]:
    view = {**settings.model_dump(), 'agent': agent.model_dump(),
            'workflow_labels': WORKFLOW_LABELS,
            'providers': {adapter: options.model_dump() for adapter, options in providers.items()},
            'openai_endpoint': endpoints.view(stored, admin=admin)}
    if admin:
        # Only the administrator sees the build cache registry, never its password.
        view['build_cache'] = build_cache.view(registry)
    return view


def _validation_error(exc: ValidationError) -> HTTPException:
    # Without the inputs: they could hold the API key.
    return HTTPException(status_code=422, detail=validation_detail(
        [{**error, 'loc': ('body', *error['loc'])} for error in exc.errors()]))


async def _live_providers(stored: endpoints.StoredEndpoint | None, adapters: list[str] | None = None,
                          ) -> tuple[OpenAIEndpoint | None, dict[str, ProviderOptions]]:
    """The saved endpoint with its key decrypted, and the provider options it offers,
    discovered live (of `adapters` only, when given).

    A saved key that can no longer be decrypted does not fail the whole response: the
    openai provider then reports it as its error, so the administrator can still load
    the Settings page and enter the key again."""
    try:
        endpoint = endpoints.resolve(stored)
    except EndpointError as exc:
        assert stored is not None
        providers = await get_provider_options(adapters, endpoint=None)
        providers['openai'] = ProviderOptions(label=stored.display_name or endpoints.DEFAULT_LABEL,
                                              error=exc.detail)
        return None, providers
    return endpoint, await get_provider_options(adapters, endpoint=endpoint)


async def _stored_providers(stored: endpoints.StoredEndpoint | None) -> dict[str, ProviderOptions]:
    """The provider lists from the database, without any discovery. A saved key that can
    no longer be decrypted is reported as the openai provider's error."""
    providers = await provider_lists.get_options(stored)
    try:
        endpoints.resolve(stored)
    except EndpointError as exc:
        if 'openai' in providers:
            providers['openai'] = providers['openai'].model_copy(update={'error': exc.detail})
    return providers


async def _store_discovered(providers: dict[str, ProviderOptions],
                            endpoint: OpenAIEndpoint | None) -> None:
    """Keep the successful results of a live discovery in the database, and the errors of
    the failed ones beside the lists already stored."""
    discovered = {adapter: options for adapter, options in providers.items()
                  # Without a readable endpoint, the openai entry is not a discovery result.
                  if adapter != 'openai' or endpoint is not None}
    await provider_lists.save_discovered(discovered)


@router.get('')
async def read_settings(user: dict = Depends(require_user)):
    try:
        admin = await _is_admin(user)
        stored = await endpoints.get_stored_endpoint()
        settings = await storage.get_settings()
        agent = await storage.get_agent_settings()
        providers = await _stored_providers(stored)
        registry = await build_cache.get_stored() if admin else None
        return _view(settings, agent, providers, stored, admin, registry)
    except Exception as exc:
        raise _error(exc) from exc


async def _save_build_cache(section: build_cache.BuildCacheInput | None, user: dict):
    try:
        if not await _is_admin(user):
            raise HTTPException(status_code=403, detail=(
                'Only the administrator can change the build cache registry.'))
        saved = await build_cache.save(section)
        logger.info('Removed the build cache registry' if saved is None
                    else 'Saved the build cache registry')
        return build_cache.view(saved)
    except Exception as exc:
        raise _error(exc) from exc


@router.put('/build-cache')
async def update_build_cache(body: Any = Body(...), user: dict = Depends(require_user)):
    """Save the build cache registry; administrator only. Returns the build_cache section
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
async def read_providers(if_stale: bool = False):
    """Discover the provider model lists, store the successful results and return the
    stored lists. By default every list is discovered at once; with `if_stale`, only those
    with no stored list or one older than the maximum age (the Settings tab's refresh
    after it opened)."""
    try:
        stored = await endpoints.get_stored_endpoint()
        adapters = None
        if if_stale:
            adapters = await provider_lists.stale_adapters(stored)
            if not adapters:
                return await _stored_providers(stored)
        endpoint, providers = await _live_providers(stored, adapters)
        await _store_discovered(providers, endpoint)
        return await _stored_providers(stored)
    except Exception as exc:
        raise _error(exc) from exc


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
        admin = await _is_admin(user)
        if changes_endpoint and not admin:
            raise HTTPException(status_code=403,
                                detail='Only the administrator can change the OpenAI endpoint.')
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
        if changes_endpoint and update.openai_endpoint is None and stored is not None:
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
            # Saving checks the selection against a live discovery, not the stored lists.
            endpoint, providers = await _live_providers(stored)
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
        agent = update.agent or await storage.get_agent_settings()
        previous = stored
        if changes_endpoint:
            await storage.save_settings(settings, endpoint, encrypted, update.agent)
            stored = await endpoints.get_stored_endpoint()
            if update.openai_endpoint is None:
                logger.info('Removed the OpenAI endpoint')
            else:
                logger.info('Saved the OpenAI endpoint')
        else:
            await storage.save_settings(settings, agent=update.agent)
        if changes_endpoint and (update.openai_endpoint is None or previous is None
                                 or previous.base_url != update.openai_endpoint.base_url):
            # The stored openai list described the endpoint that was removed or replaced.
            await provider_lists.discard('openai')
        # What the live check found is as good as a refresh.
        await _store_discovered(providers, endpoint)
        providers = await _stored_providers(stored)
        registry = await build_cache.get_stored() if admin else None
        return _view(settings, agent, providers, stored, admin, registry)
    except _Conflict as exc:
        return JSONResponse(status_code=409, content=exc.body)
    except Exception as exc:
        raise _error(exc) from exc
