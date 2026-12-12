"""Discover selectable models from the same providers used for model runs.

Discovery never sends a prompt. Missing capability metadata means only the
provider's default is safe; model names are never used to guess capabilities.
"""
import asyncio
import json
import math
import os
import tempfile
import time
from collections.abc import Iterable
from datetime import datetime, timezone
from typing import Any, Final
from urllib.parse import urlparse

import httpx
from pydantic import BaseModel, Field

from app.asyncio_utils import async_context
from app.config import PI_CREDENTIALS_DIR
from app.settings import storage
from app.settings.endpoint import OpenAIEndpoint, authorization, models_url
from app.settings.models import Adapter


class ModelOption(BaseModel):
    id: str
    label: str
    thinking_levels: list[str] = Field(default_factory=lambda: ['default'])
    # The model's context window in tokens, as its provider reports it; None when the
    # provider does not report one.
    context_window: int | None = None


class ProviderOptions(BaseModel):
    label: str
    models: list[ModelOption] = Field(default_factory=list)
    error: str | None = None
    hint: str | None = None
    # UTC time (ISO 8601) of the discovery that produced the stored list; None while no
    # list is stored for the provider.
    refreshed_at: str | None = None


class ProviderDiscoveryError(RuntimeError):
    """An actionable, credential-free discovery error safe to show in settings."""


# Fields that OpenAI-compatible servers add to their /models entries for the context
# window: OpenRouter's, then vLLM's. OpenAI's own /models reports none.
CONTEXT_WINDOW_FIELDS = ('context_length', 'max_model_len')


# Pi's thinking levels an endpoint's models can be run with (app/llm/pi.py passes the
# chosen one as --thinking), in Pi's order. 'off' is sent as reasoning effort 'none'.
ENDPOINT_THINKING_LEVELS = ('off', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max')
# The endpoint's own names of those levels, where they differ from Pi's.
ENDPOINT_LEVEL_NAMES = {'none': 'off'}
# Fields in which OpenAI-compatible servers list a model's reasoning efforts: the Codex
# model catalog's, then names other proxies use. Entries are effort names or objects
# naming one in `effort`, `level` or `id`.
THINKING_LEVEL_FIELDS = ('supported_reasoning_levels', 'supported_reasoning_efforts',
                         'reasoning_efforts', 'reasoning_levels', 'thinking_levels')
# Fields of a `reasoning` or `thinking` object (such as Splash's
# {"thinks": true, "efforts": [...], "default": "medium"}) listing the efforts, and
# saying whether the model reasons at all.
NESTED_LEVEL_FIELDS = ('efforts', 'levels', 'supported_efforts', 'supported_levels')
NESTED_REASONS_FIELDS = ('thinks', 'supported', 'enabled')
# A model that only reports it can reason gets the efforts every OpenAI-compatible server
# with reasoning accepts.
REASONING_LEVELS = ('low', 'medium', 'high')


def _reported_levels(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    levels = set()
    for entry in value:
        if isinstance(entry, dict):
            entry = next((entry[key] for key in ('effort', 'level', 'id')
                          if isinstance(entry.get(key), str)), None)
        if isinstance(entry, str):
            name = entry.strip().lower()
            levels.add(ENDPOINT_LEVEL_NAMES.get(name, name))
    return [level for level in ENDPOINT_THINKING_LEVELS if level in levels]


def _reasons(item: dict) -> bool | None:
    """Whether the entry reports that its model reasons: OpenRouter's
    `supported_parameters`, Gemini's `thinking`, a `supports_reasoning` flag or a
    `capabilities` object or list; None when it reports nothing about it."""
    parameters = item.get('supported_parameters')
    if isinstance(parameters, list):
        return 'reasoning' in parameters or 'reasoning_effort' in parameters
    for key in ('supports_reasoning', 'thinking', 'reasoning'):
        if isinstance(item.get(key), bool):
            return item[key]
    for key in ('reasoning', 'thinking'):
        if isinstance(nested := item.get(key), dict):
            for field in NESTED_REASONS_FIELDS:
                if isinstance(nested.get(field), bool):
                    return nested[field]
    capabilities = item.get('capabilities')
    if isinstance(capabilities, list):
        return 'reasoning' in capabilities or 'thinking' in capabilities
    if isinstance(capabilities, dict):
        for key in ('reasoning', 'thinking', 'supports_reasoning'):
            if isinstance(capabilities.get(key), bool):
                return capabilities[key]
    return None


def _thinking_levels(item: dict) -> list[str]:
    """The thinking levels an endpoint's /models entry reports for its model; only
    'default' when it reports none. A model's name never implies any."""
    reasons = _reasons(item)
    if reasons is False:
        return ['default']
    sources = [(item, THINKING_LEVEL_FIELDS), (item.get('capabilities'), THINKING_LEVEL_FIELDS),
               (item.get('reasoning'), NESTED_LEVEL_FIELDS),
               (item.get('thinking'), NESTED_LEVEL_FIELDS)]
    levels = next((found for source, fields in sources if isinstance(source, dict)
                   for field in fields if (found := _reported_levels(source.get(field)))), [])
    if not levels and reasons:
        levels = list(REASONING_LEVELS)
    return ['default', *levels]


def _window(item: dict, *fields: str) -> int | None:
    for field in fields:
        value = item.get(field)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value
    return None


async def _openai_models(endpoint: OpenAIEndpoint) -> list[ModelOption]:
    base_url, api_key = endpoint.base_url, endpoint.api_key
    async with httpx.AsyncClient(timeout=10) as client:
        if urlparse(base_url).hostname == 'generativelanguage.googleapis.com':
            # Runs call this endpoint through its native API as well (app/llm/pi.py).
            models = []
            params = {}
            while True:
                response = await client.get(
                    'https://generativelanguage.googleapis.com/v1beta/models',
                    headers={'x-goog-api-key': api_key}, params=params)
                response.raise_for_status()
                body = response.json()
                models.extend(ModelOption(id=item['name'].removeprefix('models/'),
                                          label=item.get('displayName') or item['name'],
                                          context_window=_window(item, 'inputTokenLimit'),
                                          thinking_levels=_thinking_levels(item))
                              for item in body['models']
                              if 'generateContent' in item.get('supportedGenerationMethods', []))
                if not body.get('nextPageToken'):
                    return models
                params = {'pageToken': body['nextPageToken']}
        response = await client.get(models_url(base_url), headers=authorization(api_key))
        response.raise_for_status()
        return [ModelOption(id=item['id'], label=item['id'],
                            context_window=_window(item, *CONTEXT_WINDOW_FIELDS),
                            thinking_levels=_thinking_levels(item))
                for item in response.json()['data']]


async def _claude_models() -> list[ModelOption]:
    from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient

    # Match bare-model execution: no project settings, tools or persisted session.
    async with async_context(tempfile.TemporaryDirectory, prefix='claude-models-') as cwd:
        options = ClaudeAgentOptions(cwd=cwd, tools=[], setting_sources=[],
                                     extra_args={'no-session-persistence': None})
        async with ClaudeSDKClient(options=options) as client:
            info = await client.get_server_info()
    models = []
    for item in (info or {}).get('models', []):
        levels = ['default']
        # ChatClaude sends effort together with adaptive thinking.
        if item.get('supportsEffort') and item.get('supportsAdaptiveThinking'):
            levels.extend(item.get('supportedEffortLevels', []))
        models.append(ModelOption(id=item['value'], label=item['displayName'],
                                  thinking_levels=list(dict.fromkeys(levels))))
    return models


async def _pi_models() -> list[ModelOption]:
    try:
        process = await asyncio.create_subprocess_exec(
            'pi', '--mode', 'rpc', '--no-session', '--no-tools', '--no-extensions',
            '--no-skills', '--no-prompt-templates', '--no-context-files', '--no-themes',
            '--no-approve',
            env={**os.environ, 'PI_CODING_AGENT_DIR': str(PI_CREDENTIALS_DIR)},
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, limit=4 * 1024 * 1024)
    except FileNotFoundError as exc:
        raise ProviderDiscoveryError(
            'Pi is not installed or is not on the API server PATH. Install Pi on the '
            'server running the API, then restart the API and refresh provider options.') from exc
    except PermissionError as exc:
        raise ProviderDiscoveryError(
            'The API server cannot execute Pi. Check the Pi executable permissions '
            'for the API user, then refresh provider options.') from exc

    stdin, stdout = process.stdin, process.stdout
    assert stdin is not None and stdout is not None  # both piped

    async def command(kind: str, **params):
        stdin.write((json.dumps({'id': kind, 'type': kind, **params}) + '\n').encode())
        await stdin.drain()
        while line := await stdout.readline():
            event = json.loads(line)
            if event.get('type') == 'response' and event.get('id') == kind:
                if not event.get('success'):
                    raise ProviderDiscoveryError(
                        'Pi rejected a model discovery command. Check its credentials '
                        'and update Pi on the API server, then refresh provider options.')
                return event['data'] if 'data' in event else {}
        code = await process.wait()
        raise ProviderDiscoveryError(
            f'Pi exited during model discovery (exit code {code}). Check that Pi starts '
            'for the API user and that PI_CREDENTIALS_DIR points to its configuration.')

    try:
        models = []
        for item in (await command('get_available_models'))['models']:
            # Ask Pi itself to resolve model-specific restrictions, including
            # custom models and provider-specific mappings, without generating.
            await command('set_model', provider=item['provider'], modelId=item['id'])
            levels = (await command('get_available_thinking_levels'))['levels']
            models.append(ModelOption(id=f'{item["provider"]}/{item["id"]}',
                                      label=f'{item["name"]} ({item["provider"]})',
                                      thinking_levels=list(dict.fromkeys(['default', *levels])),
                                      context_window=_window(item, 'contextWindow')))
        if not models:
            raise ProviderDiscoveryError(
                'Pi has no selectable models. Sign in to Pi as the API user and check '
                'PI_CREDENTIALS_DIR, then refresh provider options.')
        return models
    except (json.JSONDecodeError, KeyError) as exc:
        raise ProviderDiscoveryError(
            'Pi returned an incompatible model discovery response. Update Pi on the '
            'API server, then refresh provider options.') from exc
    finally:
        if process.returncode is None:
            process.terminate()
        try:
            await asyncio.wait_for(process.wait(), timeout=2)
        except TimeoutError:
            process.kill()
            await process.wait()


# How long a successful Claude discovery is reused. Each discovery starts the Claude CLI,
# about a second per Settings request, while its catalog changes only with the CLI
# version. Failures and empty catalogs are not kept, so "refresh provider options" after
# fixing the provider discovers again at once.
CLAUDE_CATALOG_TTL_SECONDS = 300.0
# How long one provider's discovery may take.
DISCOVERY_TIMEOUT_SECONDS = 20


def _reused(discover, ttl: float, timeout: float = DISCOVERY_TIMEOUT_SECONDS):
    """`discover`, with its last non-empty result reused for `ttl` seconds. Concurrent
    callers while nothing is cached share one discovery, which is bounded by `timeout`
    on its own: a caller that gives up does not stop it, and a stalled one must not keep
    every later caller waiting on it."""
    cached: list = []  # [(expires_at, models)]
    running: list[asyncio.Task] = []

    async def discover_reused() -> list[ModelOption]:
        loop = asyncio.get_running_loop()
        if cached and cached[0][0] > time.monotonic():
            return list(cached[0][1])
        if not running or running[0].done() or running[0].get_loop() is not loop:
            task = loop.create_task(asyncio.wait_for(discover(), timeout))
            # Retrieved even when every caller gave up waiting for it.
            task.add_done_callback(lambda done: done.cancelled() or done.exception())
            running[:] = [task]
        # A caller that gives up (its timeout) leaves the discovery to the others.
        models = await asyncio.shield(running[0])
        if models:
            cached[:] = [(time.monotonic() + ttl, list(models))]
        return list(models)

    return discover_reused


PROVIDERS = {
    'pi': ('Pi', _pi_models),
    'openai': ('OpenAI', _openai_models),
    'claude': ('Claude', _reused(_claude_models, CLAUDE_CATALOG_TTL_SECONDS)),
}


async def get_provider_options(adapters: Iterable[Adapter] | None = None, *,
                               endpoint: OpenAIEndpoint | None = None) -> dict[str, ProviderOptions]:
    """The selectable models of each adapter, or of `adapters`. The openai adapter is
    offered only with a saved OpenAI `endpoint`, labelled with its display name."""
    async def discover(adapter):
        label, discover_models = PROVIDERS[adapter]
        if adapter == 'openai':
            assert endpoint is not None
            label = endpoint.display_name or label
        try:
            models = await asyncio.wait_for(
                discover_models(endpoint) if adapter == 'openai' else discover_models(),
                timeout=DISCOVERY_TIMEOUT_SECONDS)
            models = sorted({item.id: item for item in models}.values(), key=lambda item: item.label.lower())
            return adapter, ProviderOptions(
                label=label, models=models,
                error=None if models else f'{label} reported no available models.',
                hint=('This endpoint does not report supported thinking levels; only Model default is available.'
                      if adapter == 'openai' and models
                      and all(item.thinking_levels == ['default'] for item in models)
                      else None))
        except ProviderDiscoveryError as exc:
            return adapter, ProviderOptions(label=label, error=str(exc))
        except TimeoutError:
            return adapter, ProviderOptions(
                label=label, error=f'{label} model discovery timed out. Check that the '
                'provider starts for the API user, then refresh provider options.')
        except Exception:
            # Provider errors can contain credentials or private endpoint URLs.
            return adapter, ProviderOptions(label=label, error=f'Could not load {label} models. Check the provider connection and retry.')

    selected = [adapter for adapter in (PROVIDERS if adapters is None else sorted(set(adapters)))
                if adapter in PROVIDERS and (adapter != 'openai' or endpoint is not None)]
    return dict(await asyncio.gather(*(discover(adapter) for adapter in selected)))


MAX_AGE_ENV: Final = 'PROVIDER_LISTS_MAX_AGE_SECONDS'
DEFAULT_MAX_AGE_SECONDS: Final = 3600


def lists_max_age_seconds() -> float:
    """The maximum age in seconds of the stored provider lists: the value of the environment
    variable MAX_AGE_ENV, read at each call; a value that is not a positive number counts
    as not set."""
    try:
        value = float(os.environ.get(MAX_AGE_ENV, ''))
    except ValueError:
        return float(DEFAULT_MAX_AGE_SECONDS)
    return value if math.isfinite(value) and value > 0 else float(DEFAULT_MAX_AGE_SECONDS)


async def refresh_provider_options(adapters: Iterable[Adapter] | None = None, *,
                                   endpoint: OpenAIEndpoint | None = None) -> dict[str, ProviderOptions]:
    """Discovers the models of each adapter (or of `adapters`) at once, whatever the age of
    the stored lists. A successful discovery is stored with its time; a failed one keeps
    the stored list, shown with the failure as its error."""
    discovered = await get_provider_options(adapters, endpoint=endpoint)
    stored = await storage.get_provider_lists()
    result: dict[str, ProviderOptions] = {}
    for adapter, options in discovered.items():
        if not options.error and options.models:
            now = datetime.now(timezone.utc)
            options = options.model_copy(update={'refreshed_at': now.isoformat()})
            await storage.save_provider_list(
                adapter, options.model_dump(exclude={'refreshed_at'}), now)
        elif adapter in stored:
            old = stored[adapter]
            options = ProviderOptions(
                label=options.label, models=old.get('models') or [],
                error=options.error or f'{options.label} reported no available models.',
                hint=old.get('hint'), refreshed_at=old.get('refreshed_at'))
        else:
            options = options.model_copy(update={
                'error': options.error or f'{options.label} reported no available models.',
                'refreshed_at': None})
        result[adapter] = options
    return result
