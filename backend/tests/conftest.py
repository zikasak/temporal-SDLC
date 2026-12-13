"""Never send test payloads to a developer's configured Langfuse project."""
import json
import os
import sys
import tempfile
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import cast

import httpx
import pytest
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from tests.loopback import loopback_server

# Set before application imports/.env loading. Tracing transport tests opt in
# explicitly in isolated child processes with disposable local credentials.
os.environ['LANGFUSE_TRACING_ENABLED'] = 'false'
# The OpenAI endpoint the saved_model_settings fixture stands in for.
TEST_OPENAI_BASE_URL = 'http://localhost:1234/v1'
TEST_OPENAI_API_KEY = 'test-secret-key'


@pytest.fixture
def claude_catalog(tmp_path):
    """A CLI that answers discovery requests and rejects any model prompt."""
    def install(server_info):
        script = tmp_path / 'claude'
        script.write_text(f'#!{sys.executable}\nimport json, sys\n'
                          f'SERVER_INFO = json.loads({json.dumps(server_info)!r})\n' + '''
if sys.argv[1:] == ['-v']:
    print('2.1.292 (Claude Code)')
    sys.exit()
for line in sys.stdin:
    item = json.loads(line)
    if item['type'] == 'user':
        raise RuntimeError('Discovery must never send a prompt')
    if item['type'] == 'control_request':
        print(json.dumps({'type': 'control_response', 'response': {
            'subtype': 'success', 'request_id': item['request_id'],
            'response': SERVER_INFO if item['request']['subtype'] == 'initialize' else {}}}),
            flush=True)
''')
        script.chmod(0o755)
        return str(script)

    return install


@pytest.fixture
def claude_http(monkeypatch, tmp_path):
    """The bundled Claude CLI against a loopback Anthropic endpoint: returns (replies,
    requests), where each reply is the content blocks of the next response, a (seconds,
    blocks) pair to send them after a delay, or an error body to answer with 401."""
    from app.settings.models import ModelSettings, SETTINGS_FILENAME

    requests, replies = [], []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            if self.path.split('?', 1)[0] != '/v1/messages':
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"input_tokens":100}')
                return
            # Not part of the API body; tests read which client sent the request.
            body['user_agent'] = self.headers['User-Agent']
            requests.append(body)
            blocks = replies.pop(0) if replies else [{'type': 'text', 'text': 'Unexpected request'}]
            if isinstance(blocks, tuple):
                delay, blocks = blocks
                time.sleep(delay)
            if isinstance(blocks, dict):
                replies.insert(0, blocks)
                self.send_response(401)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(json.dumps(blocks).encode())
                return
            called = any(block['type'] == 'tool_use' for block in blocks)
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.end_headers()

            def send(kind, **data):
                self.wfile.write(('event: ' + kind + '\ndata: '
                                 + json.dumps({'type': kind, **data}) + '\n\n').encode())
                self.wfile.flush()

            send('message_start', message={
                'id': f'msg_{len(requests)}', 'type': 'message', 'role': 'assistant',
                'model': body['model'], 'content': [], 'stop_reason': None,
                'stop_sequence': None, 'usage': {'input_tokens': 20, 'output_tokens': 0,
                    'cache_creation_input_tokens': 3, 'cache_read_input_tokens': 7}})
            for i, block in enumerate(blocks):
                if block['type'] == 'tool_use':
                    send('content_block_start', index=i, content_block={**block, 'input': {}})
                    send('content_block_delta', index=i, delta={
                        'type': 'input_json_delta', 'partial_json': json.dumps(block['input'])})
                elif block['type'] == 'thinking':
                    send('content_block_start', index=i,
                         content_block={'type': 'thinking', 'thinking': ''})
                    send('content_block_delta', index=i, delta={
                        'type': 'thinking_delta', 'thinking': block['thinking']})
                    send('content_block_delta', index=i, delta={
                        'type': 'signature_delta', 'signature': block['signature']})
                else:
                    send('content_block_start', index=i, content_block={'type': 'text', 'text': ''})
                    send('content_block_delta', index=i,
                         delta={'type': 'text_delta', 'text': block['text']})
                send('content_block_stop', index=i)
                if block['type'] == 'tool_use' and i < len(blocks) - 1:
                    # The CLI runs a streamed call before the response ends.
                    time.sleep(0.5)
            send('message_delta', delta={
                'stop_reason': 'tool_use' if called else 'end_turn', 'stop_sequence': None},
                usage={'output_tokens': 5})
            send('message_stop')

    with loopback_server(Handler) as server:
        for name in ('CLAUDE_CODE_OAUTH_TOKEN', 'ANTHROPIC_AUTH_TOKEN', 'ANTHROPIC_CUSTOM_HEADERS',
                     'CLAUDE_CODE_USE_BEDROCK', 'CLAUDE_CODE_USE_VERTEX',
                     'CLAUDE_CODE_USE_FOUNDRY'):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv('ANTHROPIC_BASE_URL', f'http://127.0.0.1:{server.server_port}')
        monkeypatch.setenv('ANTHROPIC_API_KEY', 'local-test-key')
        monkeypatch.setenv('CLAUDE_CONFIG_DIR', str(tmp_path / 'claude-config'))
        monkeypatch.setenv('CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC', '1')
        monkeypatch.setenv('CLAUDE_CODE_MAX_RETRIES', '0')
        (tmp_path / SETTINGS_FILENAME).write_text(ModelSettings(
            adapter='claude', model='claude-opus-5-5', thinking_level='high').model_dump_json())
        yield replies, requests


@pytest.fixture
def pi_http(monkeypatch, tmp_path):
    """The Pi CLI, as the openai adapter runs it, against a loopback OpenAI-compatible
    endpoint: returns (replies, requests) as claude_http does, each reply the content
    blocks of the next response in Claude's form (text and tool_use), a (seconds, blocks)
    pair to send them after a delay, or an error body to answer with 401."""
    from app.settings.models import ModelSettings, SETTINGS_FILENAME

    requests, replies = [], []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            body['authorization'] = self.headers.get('Authorization')
            requests.append(body)
            blocks = replies.pop(0) if replies else [{'type': 'text', 'text': 'Unexpected request'}]
            if isinstance(blocks, tuple):
                delay, blocks = blocks
                time.sleep(delay)
            if isinstance(blocks, dict):
                self.send_response(401)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(json.dumps(blocks).encode())
                return
            calls = [{'index': i, 'id': block['id'], 'type': 'function',
                      'function': {'name': block['name'],
                                   'arguments': json.dumps(block['input'])}}
                     for i, block in enumerate(item for item in blocks
                                               if item['type'] == 'tool_use')]
            text = ''.join(block['text'] for block in blocks if block['type'] == 'text')
            base = {'id': f'completion-{len(requests)}', 'object': 'chat.completion.chunk',
                    'created': 1, 'model': body['model']}
            delta: dict = {'role': 'assistant', 'content': text or None}
            if calls:
                delta['tool_calls'] = calls
            chunks = [{**base, 'choices': [{'index': 0, 'delta': delta, 'finish_reason': None}]},
                      {**base, 'choices': [{'index': 0, 'delta': {},
                                            'finish_reason': 'tool_calls' if calls else 'stop'}]},
                      {**base, 'choices': [], 'usage': {'prompt_tokens': 20,
                                                        'completion_tokens': 5,
                                                        'total_tokens': 25}}]
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.end_headers()
            for chunk in chunks:
                self.wfile.write(f'data: {json.dumps(chunk)}\n\n'.encode())
            self.wfile.write(b'data: [DONE]\n\n')

    with loopback_server(Handler) as server:
        # What the worker hands a coding container for the openai adapter.
        monkeypatch.setenv('OPENAI_BASE_URL', f'http://127.0.0.1:{server.server_port}/v1')
        monkeypatch.setenv('OPENAI_API_KEY', 'local-test-key')
        # No developer's Pi login, settings or MCP servers.
        monkeypatch.setenv('PI_CODING_AGENT_DIR', str(tmp_path / 'pi-agent'))
        (tmp_path / SETTINGS_FILENAME).write_text(ModelSettings(
            adapter='openai', model='test-model', thinking_level='high').model_dump_json())
        yield replies, requests


@pytest.fixture(scope='session')
async def temporal_server():
    """The local Temporal dev server every test shares, one per xdist worker, with the
    repository's search attributes registered: executions started with them need it,
    since the time-skipping server cannot register them, and it tells a parent that its
    child was terminated and terminates children with their parent. Tests on it keep to
    their own task queues and unique workflow IDs; one that lists executions takes a
    namespace of its own (tests.dev_server.own_namespace)."""
    from app.temporal.search_attributes import ensure_search_attributes
    from tests.dev_server import start_dev_server

    async with await start_dev_server() as env:
        await ensure_search_attributes(env.client)
        yield env


@pytest.fixture(scope='session')
async def time_skipping_server():
    """The time-skipping Temporal test server every test that skips time shares, one per
    xdist worker."""
    from temporalio.testing import WorkflowEnvironment

    async with await WorkflowEnvironment.start_time_skipping() as env:
        yield env


@pytest.fixture(autouse=True)
def no_conversation_storage(monkeypatch):
    """Tests never reach a developer's S3 storage; a test that saves conversations
    supplies an in-memory one."""
    from app.llm import saved_conversations

    monkeypatch.setattr(saved_conversations, 'get_store', lambda: None)


class MemoryConversationStore:
    """The shared S3 storage, as every worker sees it."""

    def __init__(self):
        self.objects = {}

    def load(self, name):
        return self.objects.get(name)

    def save(self, name, data):
        self.objects[name] = data


@pytest.fixture
def conversation_storage(monkeypatch):
    from app.llm import saved_conversations

    store = MemoryConversationStore()
    monkeypatch.setattr(saved_conversations, 'get_store', lambda: store)
    return store


@pytest.fixture(autouse=True)
def no_database(monkeypatch):
    """Tests never use a database: any connection attempt fails the test that makes it,
    so that none silently reads or writes a developer's PostgreSQL. A test replaces the
    storage functions it needs with in-memory stand-ins instead."""
    import psycopg

    def connect(*args, **kwargs):
        pytest.fail("A test reached the database; replace the storage it uses with a stand-in")

    monkeypatch.setattr(psycopg.AsyncConnection, "connect", connect)
    monkeypatch.setattr(psycopg.Connection, "connect", connect)


def replace_everywhere(monkeypatch, original, stand_in):
    """Replace `original` in every application module, including those that imported it
    by name."""
    for module in list(sys.modules.values()):
        if getattr(module, "__name__", "").split(".")[0] != "app":
            continue
        for name, value in list(vars(module).items()):
            if value is original:
                monkeypatch.setattr(module, name, stand_in)


@pytest.fixture(autouse=True)
def workflow_registry(monkeypatch):
    """The IDs of started sessions and requests, in memory instead of PostgreSQL."""
    from app.temporal import registry

    registered = set()

    async def ensure_schema():
        pass

    async def register(workflow_id):
        registered.add(workflow_id)

    async def is_registered(workflow_id):
        return workflow_id in registered

    for function in (ensure_schema, register, is_registered):
        replace_everywhere(monkeypatch, getattr(registry, function.__name__), function)
    return registered


@pytest.fixture(autouse=True)
def requirements_store(monkeypatch):
    """The requirements store, without PostgreSQL: it knows no task flow, so lookups and
    agents resolve requirements as they do without it, and writes are dropped. A test of
    the store replaces these with stand-ins of its own."""
    from app.requirements import store

    async def nothing(*args, **kwargs):
        return None

    async def none_found(*args, **kwargs):
        return []

    for name in ("ensure_schema", "link_flow", "flow_baseline", "sync_baseline",
                 "write_session", "assign_components", "apply_mapping", "copy_flow", "read",
                 "components_of", "delete_flows"):
        monkeypatch.setattr(store, name, nothing)
    for name in ("baseline", "flows_linked_before"):
        monkeypatch.setattr(store, name, none_found)
    return store


@pytest.fixture(autouse=True)
def chat_requirements_storage(monkeypatch):
    """What links chat branches to the requirements sessions they started, in memory
    instead of PostgreSQL: no chat has started a session to begin with, a fork is
    recorded only for a session started from a chat or forked from one, and what is
    recorded is what a later read returns. A test of the links replaces these functions
    with stand-ins of its own."""
    import uuid
    from datetime import datetime, timezone

    from app.chat_requirements import storage

    state = {"heads": {}, "claims": {}, "sessions": {}}

    async def ensure_schema():
        pass

    async def set_head(chat_session_id, request_id):
        state["heads"][chat_session_id] = request_id

    async def head(chat_session_id):
        return state["heads"].get(chat_session_id)

    async def claim(chat_session_id, request_id):
        if any(row["chat_session_id"] == chat_session_id and not row["released"]
               for row in state["claims"].values()):
            return None
        token = uuid.uuid4().hex
        state["claims"][token] = {
            "claim_id": token, "chat_session_id": chat_session_id, "request_id": request_id,
            "session_id": None, "task_flow_id": None, "released": False,
            "created_at": datetime.now(timezone.utc)}
        return token

    async def complete(token, session_id, task_flow_id):
        row = state["claims"].get(token)
        if row is None:
            return
        row.update(session_id=session_id, task_flow_id=task_flow_id)
        state["sessions"][session_id] = {
            "session_id": session_id, "task_flow_id": task_flow_id, "claim_id": token,
            "parent_session_id": None, "created_at": row["created_at"]}

    async def delete(session_id):
        for token, row in list(state["claims"].items()):
            if row["session_id"] == session_id:
                del state["claims"][token]
        state["sessions"].pop(session_id, None)

    async def release(session_id):
        for row in state["claims"].values():
            if row["session_id"] == session_id:
                row["released"] = True

    async def origin(chat_session_id):
        for row in state["claims"].values():
            if row["chat_session_id"] == chat_session_id and not row["released"]:
                return dict(row)
        return None

    async def add_fork(session_id, task_flow_id, parent_session_id):
        parent = state["sessions"].get(parent_session_id)
        if parent is None:
            return False
        state["sessions"][session_id] = {
            "session_id": session_id, "task_flow_id": task_flow_id,
            "claim_id": parent["claim_id"], "parent_session_id": parent_session_id,
            "created_at": datetime.now(timezone.utc)}
        return True

    async def forks(claim_id):
        return [dict(row) for row in state["sessions"].values()
                if row["claim_id"] == claim_id and row["parent_session_id"] is not None]

    async def of_session(session_id):
        row = state["sessions"].get(session_id)
        if row is None:
            return None
        claim_row = state["claims"].get(row["claim_id"], {})
        return {**row, "chat_session_id": claim_row.get("chat_session_id"),
                "request_id": claim_row.get("request_id")}

    for function in (ensure_schema, set_head, head, claim, complete, delete, release, origin,
                     add_fork, forks, of_session):
        monkeypatch.setattr(storage, function.__name__, function)
    return state


@pytest.fixture(autouse=True)
def global_skills(monkeypatch):
    """The global skills, without PostgreSQL: none is uploaded, so agents get only the
    local skills of their repository. A test of the skills replaces these itself."""
    from app.skills import storage

    async def nothing(*args, **kwargs):
        return None

    async def none_found(*args, **kwargs):
        return []

    monkeypatch.setattr(storage, "ensure_schema", nothing)
    for name in ("skills_for", "list_skills"):
        monkeypatch.setattr(storage, name, none_found)
    return storage


@pytest.fixture(autouse=True)
def mention_history(monkeypatch):
    """Each delivery's mentions, oldest first, in memory instead of PostgreSQL: keyed by
    session, then by (comment type, comment id), holding (mention, recorded_by)."""
    from app.delivery import mentions

    deliveries = {}

    def key(mention):
        return mention["comment_type"], mention["comment_id"]

    async def ensure_schema():
        pass

    async def add(session_id, mention, recording=None):
        rows = deliveries.setdefault(session_id, {})
        if key(mention) not in rows:
            rows[key(mention)] = (dict(mention), recording)
            return True
        return bool(recording) and rows[key(mention)][1] == recording

    async def recording(session_id, comment_type, comment_id):
        row = deliveries.get(session_id, {}).get((comment_type, comment_id))
        return None if row is None else (row[1] or "")

    async def save(session_id, mention):
        rows = deliveries.setdefault(session_id, {})
        saved, recorded_by = rows.get(key(mention), ({}, None))
        rows[key(mention)] = ({"body": saved.get("body", ""), **mention}, recorded_by)

    async def body(session_id, comment_type, comment_id):
        row = deliveries.get(session_id, {}).get((comment_type, comment_id))
        return row[0].get("body") if row else None

    async def history(session_id):
        return [dict(mention) for mention, _ in deliveries.get(session_id, {}).values()]

    for function in (ensure_schema, add, recording, save, body, history):
        replace_everywhere(monkeypatch, getattr(mentions, function.__name__), function)
    return deliveries


@pytest.fixture(autouse=True)
def saved_model_settings(monkeypatch):
    """Replace the external settings store for tests of the Docker lifecycle."""
    from app import docker_agents
    from app.settings.models import ModelSettings, WORKFLOW_LABELS

    settings = {key: ModelSettings(model='test-model') for key in WORKFLOW_LABELS}

    async def load(workflow_type):
        return settings[workflow_type]

    monkeypatch.setattr(docker_agents, 'get_workflow_settings', load)
    # The agent settings saved in Settings: their defaults unless a test saves others.
    from app.settings import storage
    from app.settings.models import AgentSettings

    async def agent_settings():
        return AgentSettings()

    replace_everywhere(monkeypatch, storage.get_agent_settings, agent_settings)
    # The OpenAI endpoint saved in Settings, which the stand-in model uses; its absence
    # is tested on its own.
    from app.settings.endpoint import OpenAIEndpoint

    async def endpoint():
        return OpenAIEndpoint(base_url=TEST_OPENAI_BASE_URL, api_key=TEST_OPENAI_API_KEY)

    monkeypatch.setattr(docker_agents, 'get_openai_endpoint', endpoint)
    return settings


@pytest.fixture(autouse=True)
def stored_provider_lists(monkeypatch):
    """The stored provider model lists, in memory instead of PostgreSQL: none stored to
    begin with, and what is saved is what a later read returns. A test of the lists
    replaces these functions with stand-ins of its own."""
    import copy

    from app.settings import storage

    lists = {}

    async def save_provider_list(adapter, options, discovered_at):
        lists[adapter] = {**copy.deepcopy(options), "refreshed_at": discovered_at.isoformat()}

    async def get_provider_lists():
        return copy.deepcopy(lists)

    monkeypatch.setattr(storage, "save_provider_list", save_provider_list)
    monkeypatch.setattr(storage, "get_provider_lists", get_provider_lists)
    return lists


@pytest.fixture
def created_container(tmp_path, monkeypatch):
    """Run the lifecycle against stand-in Docker; return create args and settings input."""
    async def run():
        created = []

        async def docker(*args, **kwargs):
            if args[0] == 'create':
                created.extend(args)
            return '{"ExitCode": 0}' if args[0] == 'inspect' else ''

        from app import docker_agents  # after the environment above is set

        monkeypatch.setattr(docker_agents, 'docker', docker)
        work = Path(tempfile.mkdtemp(dir=tmp_path))
        (work / 'workspace').mkdir()
        (work / 'workspace' / 'input.json').write_text('{}')
        await docker_agents.run_agent(
            'implementation', 'session-1', work / 'workspace', work / 'output', 'service',
            tmp_path / 'agent.log', paused=tmp_path / 'paused',
            image_build=docker_agents.default_agent_image('implementation', 'service'))
        from app.settings.models import ModelSettings, SETTINGS_FILENAME
        return created, ModelSettings.model_validate_json(
            (work / 'workspace' / SETTINGS_FILENAME).read_text())

    return run


@pytest.fixture
def repository_selection():
    return {"provider": "github", "repository_id": 42, "full_name": "octocat/private-project",
            "html_url": "https://github.com/octocat/private-project", "private": True,
            "branch": "feature/one"}


@pytest.fixture(scope="session")
def app_private_key():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                             serialization.NoEncryption()).decode()


@pytest.fixture
def github_connection(monkeypatch, github_http, app_private_key):
    """save(token) stores GitHub App 123 (my-app), installed on octocat as installation
    99, whose installation tokens are `token`. Returns the stored row."""
    from datetime import datetime, timezone

    from app.github import storage

    def save(token):
        key = Fernet.generate_key()
        row = {"app_id": 123, "app_slug": "my-app", "installation_id": 99, "account": "octocat",
               "encrypted_private_key": Fernet(key).encrypt(app_private_key.encode()),
               "bot_user_id": 77, "validated_at": datetime(2026, 1, 1, tzinfo=timezone.utc)}

        async def get_connection():
            return row

        monkeypatch.setattr(storage, "GITHUB_TOKEN_ENCRYPTION_KEY", key.decode())
        monkeypatch.setattr(storage, "get_connection", get_connection)
        github_http[0]["/app/installations/99/access_tokens"] = httpx.Response(
            201, json={"token": token, "expires_at": "2026-01-01T01:00:00Z"})
        return row

    return save


@pytest.fixture
def github_http(monkeypatch):
    """Mock only GitHub's wire responses, not the connector's behavior."""
    from app.github import client

    responses = {}
    requests = []
    async_client = httpx.AsyncClient

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        response = responses[request.url.path]
        if isinstance(response, Exception):
            raise response
        return cast(httpx.Response, response(request) if callable(response) else response)

    def create_client(**kwargs):
        return async_client(transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setattr(client.httpx, "AsyncClient", create_client)
    return responses, requests
