"""Settings catalog against the providers' HTTP and CLI protocols, without model calls."""
import asyncio
import json
import os
import sys

import httpx
import pytest
from fastapi import FastAPI

from app.api.routes.settings import router
from app.settings import endpoint as endpoints
from app.settings import providers
from app.settings.endpoint import OpenAIEndpoint


@pytest.fixture(autouse=True)
def saved_endpoint(monkeypatch):
    """The OpenAI endpoint saved in Settings, in place of its table; none by default."""
    saved: dict[str, OpenAIEndpoint | None] = {'endpoint': None}

    async def load():
        return saved['endpoint']

    monkeypatch.setattr(endpoints, 'get_openai_endpoint', load)
    return saved


@pytest.fixture
async def client():
    app = FastAPI()
    app.include_router(router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        yield client


async def test_openai_catalog_reads_reported_effort_and_windows_without_guessing(
        client, monkeypatch, saved_endpoint):
    requests = []

    def serve(request):
        requests.append(request)
        # OpenAI's own entries report no context window or effort; OpenRouter and vLLM add
        # their windows, OpenRouter whether a model reasons, the Codex catalog its efforts.
        return httpx.Response(200, json={'data': [
            {'id': 'custom/model', 'context_length': 131072,
             'supported_parameters': ['tools', 'reasoning']},
            {'id': 'reasoning-model'},
            {'id': 'served-model', 'max_model_len': 32768},
            {'id': 'catalog-model', 'supported_reasoning_levels': [
                {'effort': 'none'}, {'effort': 'high'}, {'effort': 'low'}, {'effort': 'xhigh'},
                {'effort': 'unknown'}]},
            {'id': 'plain-model', 'supported_parameters': ['tools']},
            {'id': 'thinking-model', 'capabilities': ['completion', 'thinking']},
            # Splash's report, efforts nested in a reasoning object.
            {'id': 'splash-model', 'max_model_len': 524288, 'context_length': 524288,
             'reasoning': {'thinks': True, 'default': 'medium',
                           'efforts': ['minimal', 'low', 'medium', 'high', 'xhigh']}},
            {'id': 'still-model', 'reasoning': {'thinks': False, 'efforts': ['low']}}]})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(providers.httpx, 'AsyncClient', lambda **kwargs: real_client(
        transport=httpx.MockTransport(serve), **kwargs))
    saved_endpoint['endpoint'] = OpenAIEndpoint(
        base_url='https://configured-provider.test/v1/', api_key='test-key')
    monkeypatch.setattr(providers, 'PROVIDERS', {'openai': ('OpenAI', providers._openai_models)})
    response = await client.get('/settings/providers')
    assert response.status_code == 200
    models = response.json()['openai']['models']
    assert [(item['id'], item['thinking_levels'], item['context_window']) for item in models] == [
        ('catalog-model', ['default', 'off', 'low', 'high', 'xhigh'], None),
        ('custom/model', ['default', 'low', 'medium', 'high'], 131072),
        ('plain-model', ['default'], None),
        ('reasoning-model', ['default'], None),
        ('served-model', ['default'], 32768),
        ('splash-model', ['default', 'minimal', 'low', 'medium', 'high', 'xhigh'], 524288),
        ('still-model', ['default'], None),
        ('thinking-model', ['default', 'low', 'medium', 'high'], None)]
    # Some models report their levels, so no endpoint-wide notice of only the default.
    assert response.json()['openai']['hint'] is None
    assert len(requests) == 1
    assert str(requests[0].url) == 'https://configured-provider.test/v1/models'
    assert requests[0].headers['Authorization'] == 'Bearer test-key'


async def test_claude_catalog_reads_model_capabilities_without_sending_a_prompt(
        client, monkeypatch, claude_catalog):
    from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

    cli = claude_catalog(server_info={'models': [
        {'value': 'smart', 'displayName': 'Smart', 'supportsEffort': True,
         'supportsAdaptiveThinking': True, 'supportedEffortLevels': ['low', 'high']},
        {'value': 'fast', 'displayName': 'Fast'},
    ]})
    monkeypatch.setattr(SubprocessCLITransport, '_find_cli', lambda _: cli)
    monkeypatch.setattr(providers, 'PROVIDERS', {'claude': ('Claude', providers._claude_models)})
    response = await client.get('/settings/providers')
    assert response.status_code == 200
    assert [(item['id'], item['thinking_levels']) for item in response.json()['claude']['models']] == [
        ('fast', ['default']), ('smart', ['default', 'low', 'high'])]


async def test_claude_catalog_is_reused_once_discovered_and_a_failure_is_retried(
        client, monkeypatch):
    launches = []

    async def discover():
        launches.append(None)
        if len(launches) == 1:
            raise providers.ProviderDiscoveryError('Claude is not signed in.')
        return [providers.ModelOption(id='smart', label='Smart')]

    monkeypatch.setattr(providers, 'PROVIDERS', {
        'claude': ('Claude', providers._reused(discover, providers.CLAUDE_CATALOG_TTL_SECONDS))})
    failed = (await client.get('/settings/providers')).json()['claude']
    assert failed['models'] == [] and failed['error'] == 'Claude is not signed in.'
    for _ in range(2):
        catalog = (await client.get('/settings/providers')).json()['claude']
        assert [item['id'] for item in catalog['models']] == ['smart']
    assert len(launches) == 2


async def test_stalled_claude_discovery_is_given_up_and_the_next_request_discovers_again(
        client, monkeypatch):
    launches, stopped = [], []

    async def discover():
        launches.append(None)
        if len(launches) == 1:
            try:
                await asyncio.Event().wait()  # the CLI never answers
            finally:
                stopped.append(None)
        return [providers.ModelOption(id='smart', label='Smart')]

    monkeypatch.setattr(providers, 'PROVIDERS', {'claude': ('Claude', providers._reused(
        discover, providers.CLAUDE_CATALOG_TTL_SECONDS, timeout=0.2))})
    stalled = (await client.get('/settings/providers')).json()['claude']
    assert stalled['models'] == [] and 'timed out' in stalled['error']
    assert stopped, 'the stalled discovery was left running'
    catalog = (await client.get('/settings/providers')).json()['claude']
    assert [item['id'] for item in catalog['models']] == ['smart']
    assert len(launches) == 2


async def test_google_catalog_follows_pages_and_excludes_embedding_models(
        client, monkeypatch, saved_endpoint):
    requests = []

    def serve(request):
        requests.append(request)
        if request.url.params.get('pageToken') == 'next':
            return httpx.Response(200, json={'models': [
                {'name': 'models/custom-chat', 'displayName': 'Chat', 'inputTokenLimit': 1048576,
                 'supportedGenerationMethods': ['generateContent']},
                {'name': 'models/custom-thinking', 'displayName': 'Thinking', 'thinking': True,
                 'supportedGenerationMethods': ['generateContent']}]})
        return httpx.Response(200, json={'models': [
            {'name': 'models/embedding', 'supportedGenerationMethods': ['embedContent']}],
            'nextPageToken': 'next'})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(providers.httpx, 'AsyncClient', lambda **kwargs: real_client(
        transport=httpx.MockTransport(serve), **kwargs))
    saved_endpoint['endpoint'] = OpenAIEndpoint(
        base_url='https://generativelanguage.googleapis.com/v1beta/openai', api_key='google-test-key')
    monkeypatch.setattr(providers, 'PROVIDERS', {'openai': ('OpenAI', providers._openai_models)})
    response = await client.get('/settings/providers')
    assert response.status_code == 200
    assert response.json()['openai']['models'] == [
        {'id': 'custom-chat', 'label': 'Chat', 'thinking_levels': ['default'],
         'context_window': 1048576},
        {'id': 'custom-thinking', 'label': 'Thinking',
         'thinking_levels': ['default', 'low', 'medium', 'high'], 'context_window': None}]
    assert len(requests) == 2
    assert all(request.headers['x-goog-api-key'] == 'google-test-key' for request in requests)


async def test_pi_catalog_queries_levels_for_each_exact_model(client, tmp_path, monkeypatch):
    log = tmp_path / 'commands.jsonl'
    cli = tmp_path / 'pi'
    cli.write_text(f'#!{sys.executable}\n' + f'LOG = {str(log)!r}\n' + '''
import json, os, sys
selected = None
if '--no-mcp' in sys.argv:
    sys.exit('Error: Unknown option: --no-mcp')  # Pi 1.0.0, pinned in the Docker images.
assert os.environ['PI_CODING_AGENT_DIR'].endswith('provider-config')
assert '--no-session' in sys.argv and '--no-extensions' in sys.argv
for line in sys.stdin:
    command = json.loads(line)
    with open(LOG, 'a') as log:
        log.write(json.dumps(command) + '\\n')
    kind = command['type']
    if kind == 'get_available_models':
        data = {'models': [{'provider': 'custom', 'id': 'fast', 'name': 'Fast'},
                           {'provider': 'custom', 'id': 'smart', 'name': 'Smart',
                            'contextWindow': 200000, 'maxTokens': 64000}]}
    elif kind == 'set_model':
        assert command['provider'] == 'custom'
        selected = command['modelId']
        data = {}
    elif kind == 'get_available_thinking_levels':
        data = {'levels': ['off'] if selected == 'fast' else ['low', 'high', 'max']}
    else:
        raise AssertionError('Discovery must never send a prompt')
    print(json.dumps({'id': command['id'], 'type': 'response', 'success': True, 'data': data}), flush=True)
''')
    cli.chmod(0o755)
    monkeypatch.setenv('PATH', f'{tmp_path}{os.pathsep}{os.environ["PATH"]}')
    monkeypatch.setattr(providers, 'PI_CREDENTIALS_DIR', tmp_path / 'provider-config')
    monkeypatch.setattr(providers, 'PROVIDERS', {'pi': ('Pi', providers._pi_models)})
    response = await client.get('/settings/providers')
    assert response.status_code == 200
    assert [(item['id'], item['thinking_levels'], item['context_window'])
            for item in response.json()['pi']['models']] == [
        ('custom/fast', ['default', 'off'], None),
        ('custom/smart', ['default', 'low', 'high', 'max'], 200000)]
    assert [json.loads(line)['type'] for line in log.read_text().splitlines()] == [
        'get_available_models', 'set_model', 'get_available_thinking_levels',
        'set_model', 'get_available_thinking_levels']


async def test_missing_pi_executable_identifies_the_api_server_setup(client, tmp_path, monkeypatch):
    monkeypatch.setenv('PATH', str(tmp_path))
    monkeypatch.setattr(providers, 'PROVIDERS', {'pi': ('Pi', providers._pi_models)})
    response = await client.get('/settings/providers')
    assert response.status_code == 200
    catalog = response.json()['pi']
    assert catalog['models'] == []
    assert 'not installed' in catalog['error']
    assert 'API server PATH' in catalog['error']
