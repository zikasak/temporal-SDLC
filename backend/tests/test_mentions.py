"""Mentions of a session repository's files, folders and skills (app.mentions): what the
picker lists, what the viewer may read, and how the HTTP API reports the rest."""
import json
import subprocess
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.api.routes import auth
from app.api.routes import mentions as mention_routes
from app.mentions import index
from app.skills.files import Skill

SESSION = 'requirements-session-' + 'a' * 32
CHAT = 'llm-request-' + 'b' * 32
SKILL_MD = '---\nname: {name}\ndescription: {description}\n---\n{body}\n'


def git(*args: str, cwd: Path) -> str:
    return subprocess.run(['git', *args], cwd=cwd, check=True, capture_output=True,
                          text=True).stdout.strip()


def write(root: Path, path: str, data: str | bytes) -> None:
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, bytes):
        target.write_bytes(data)
    else:
        target.write_text(data)


def commit(root: Path) -> str:
    """Commit everything in the working copy and record it as the checked-out commit."""
    git('add', '-A', cwd=root)
    git('-c', 'user.name=t', '-c', 'user.email=t@example.com', 'commit', '-q', '-m', 'c',
        cwd=root)
    head = git('rev-parse', 'HEAD', cwd=root)
    (root.parent / 'repository.json').write_text(json.dumps({'commit': head}))
    return head


@pytest.fixture
def generated(tmp_path, monkeypatch):
    base = tmp_path / 'generated'
    monkeypatch.setattr(index, 'GENERATED_CODE_DIR', base)
    index._files_cache.clear()
    return base


@pytest.fixture
def checkout(generated):
    """A session's checkout: source files, a link, an untracked file, a submodule entry,
    a binary file and a local skill."""
    root = generated / SESSION / 'repository'
    root.mkdir(parents=True)
    git('init', '-q', cwd=root)
    write(root, 'README.md', '# Project\n')
    write(root, 'backend/app/config.py', 'DEBUG = False\n')
    write(root, 'docs/My notes.md', 'notes\n')
    write(root, 'logo.png', b'\x89PNG\0\0data')
    write(root, '.agents/skills/review/SKILL.md',
          SKILL_MD.format(name='review', description='Local review', body='Review well.'))
    write(root, '.agents/skills/review/checklist.md', '- one\n')
    (root / 'readme-link').symlink_to('README.md')
    commit(root)
    git('update-index', '--add', '--cacheinfo',
        f'160000,{git("rev-parse", "HEAD", cwd=root)},vendor/lib', cwd=root)
    write(root, 'scratch.txt', 'not tracked\n')
    return root


@pytest.fixture
async def client():
    app = FastAPI()
    app.include_router(mention_routes.router)
    app.dependency_overrides[auth.require_user] = lambda: {'id': 1, 'login': 'u'}
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
        yield client


@pytest.fixture
def global_review(tmp_path, global_skills):
    """A global skill named like the local one, and another only the global one has."""
    folders = {}
    for name, description in (('review', 'Global review'), ('style', 'Global style')):
        folder = tmp_path / 'global' / name
        write(folder, 'SKILL.md', SKILL_MD.format(name=name, description=description,
                                                  body=f'{description} body.'))
        folders[name] = Skill(name, description, folder, 'global')
    selected: list[str] = []

    async def skills_for(workflow_type):
        selected.append(workflow_type)
        return list(folders.values())

    global_skills.skills_for = skills_for
    return selected


async def test_the_index_lists_tracked_regular_files_and_the_session_skills(
        checkout, client, global_review):
    response = await client.get(f'/mentions/{SESSION}')
    assert response.status_code == 200
    body = response.json()
    assert body['commit'] == git('rev-parse', 'HEAD', cwd=checkout)
    # No link, no submodule and nothing untracked: only what read_file can read.
    assert body['files'] == ['.agents/skills/review/SKILL.md',
                             '.agents/skills/review/checklist.md', 'README.md',
                             'backend/app/config.py', 'docs/My notes.md', 'logo.png']
    assert body['truncated'] is False
    # The local skill hides the global one of the same name, as in the model's turn.
    assert body['skills'] == [
        {'name': 'review', 'description': 'Local review', 'source': 'local'},
        {'name': 'style', 'description': 'Global style', 'source': 'global'},
    ]
    assert global_review == ['requirements']


@pytest.mark.parametrize('session_id, workflow_type', [
    ('onboarding-session-' + 'c' * 32, 'api_design'),
    ('architecture-session-' + 'c' * 32, 'api_design'),
    ('api-design-session-' + 'c' * 32, 'api_design'),
    (CHAT, 'chat'),
])
async def test_each_session_lists_the_global_skills_of_its_model(
        generated, client, global_review, session_id, workflow_type):
    root = generated / session_id / 'repository'
    root.mkdir(parents=True)
    git('init', '-q', cwd=root)
    write(root, 'a.txt', 'a\n')
    commit(root)
    response = await client.get(f'/mentions/{session_id}')
    assert response.status_code == 200
    assert global_review == [workflow_type]


async def test_a_new_commit_is_listed_again(checkout, client):
    first = (await client.get(f'/mentions/{SESSION}')).json()
    write(checkout, 'added.py', 'x = 1\n')
    head = commit(checkout)
    second = (await client.get(f'/mentions/{SESSION}')).json()
    assert 'added.py' not in first['files']
    assert second['commit'] == head and 'added.py' in second['files']


async def test_a_larger_repository_is_cut_and_marked_truncated(checkout, client, monkeypatch):
    monkeypatch.setattr(index, 'MAX_INDEX_FILES', 2)
    body = (await client.get(f'/mentions/{SESSION}')).json()
    assert body['files'] == ['.agents/skills/review/SKILL.md',
                             '.agents/skills/review/checklist.md']
    assert body['truncated'] is True


async def test_the_viewer_reads_a_tracked_file(checkout, client):
    response = await client.get(f'/mentions/{SESSION}/file',
                                params={'path': 'docs/My notes.md'})
    assert response.status_code == 200
    assert response.json() == {
        'path': 'docs/My notes.md', 'commit': git('rev-parse', 'HEAD', cwd=checkout),
        'content': 'notes\n', 'binary': False, 'truncated': False, 'size': 6}


async def test_a_binary_file_is_shown_without_its_content(checkout, client):
    body = (await client.get(f'/mentions/{SESSION}/file', params={'path': 'logo.png'})).json()
    assert body['binary'] is True and body['content'] == ''


async def test_a_long_file_is_cut_without_splitting_a_character(checkout, client, monkeypatch):
    monkeypatch.setattr(index, 'VIEW_BYTES', 8)
    write(checkout, 'long.txt', 'abcdefgé and more')
    commit(checkout)
    body = (await client.get(f'/mentions/{SESSION}/file', params={'path': 'long.txt'})).json()
    assert body['content'] == 'abcdefg'
    assert body['truncated'] is True and body['size'] == len('abcdefgé and more'.encode())


@pytest.mark.parametrize('path', [
    '../repository.json', '/etc/passwd', 'backend/../README.md', 'readme-link',
    'scratch.txt', 'vendor/lib', 'backend/app', 'missing.py',
])
async def test_the_viewer_reads_nothing_outside_the_index(checkout, client, path):
    response = await client.get(f'/mentions/{SESSION}/file', params={'path': path})
    assert response.status_code == 404


async def test_the_viewer_reads_a_skill_the_session_gets(checkout, client, global_review):
    local = await client.get(f'/mentions/{SESSION}/skills/review')
    assert local.status_code == 200
    assert local.json() == {
        'name': 'review', 'description': 'Local review', 'source': 'local',
        'content': SKILL_MD.format(name='review', description='Local review',
                                   body='Review well.'),
        'files': ['SKILL.md', 'checklist.md']}
    remote = (await client.get(f'/mentions/{SESSION}/skills/style')).json()
    assert remote['source'] == 'global' and 'Global style body.' in remote['content']
    missing = await client.get(f'/mentions/{SESSION}/skills/unknown')
    assert missing.status_code == 404


async def test_a_chat_without_a_repository_reads_its_global_skills(
        generated, client, global_review):
    assert (await client.get(f'/mentions/{CHAT}')).status_code == 409
    response = await client.get(f'/mentions/{CHAT}/skills/style')
    assert response.status_code == 200 and response.json()['source'] == 'global'


@pytest.mark.parametrize('suffix', ['', '/file?path=README.md'])
async def test_a_session_without_a_checkout_is_not_ready(generated, client, suffix):
    response = await client.get(f'/mentions/{SESSION}{suffix}')
    assert response.status_code == 409
    assert response.json()['detail'] == 'The repository is not checked out yet'


@pytest.mark.parametrize('session_id', [
    'fix-session-' + 'a' * 32, 'requirements-session-short',
    'requirements-session-' + 'g' * 32, 'llm-request-' + 'A' * 32,
])
async def test_an_id_of_no_session_with_a_composer_is_not_found(generated, client, session_id):
    response = await client.get(f'/mentions/{session_id}')
    assert response.status_code == 404


async def test_global_skill_storage_failure_still_lists_the_files(
        checkout, client, global_skills):
    async def unavailable(workflow_type):
        raise OSError('database down')

    global_skills.skills_for = unavailable
    body = (await client.get(f'/mentions/{SESSION}')).json()
    assert 'README.md' in body['files']
    assert [skill['name'] for skill in body['skills']] == ['review']


async def test_mentions_require_a_signed_in_user(checkout):
    from app.api.main import app
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
        response = await client.get(f'/mentions/{SESSION}')
    assert response.status_code == 401


async def test_a_chat_request_names_its_session_for_mentions(monkeypatch):
    """A follow-up request of a chat continues its first request's session, whose
    checkout the mentions read: the client learns it from the request."""
    from app.api.routes import llm_requests

    follow_up = 'llm-request-' + 'c' * 32

    async def get_llm_request(request_id):
        return {'request_id': request_id, 'status': 'running', 'result': None, 'error': None,
                'messages': [], 'parent_request_id': CHAT, 'session_id': CHAT,
                'generated_documents': [], 'repository': None}

    monkeypatch.setattr(llm_requests, 'get_llm_request', get_llm_request)
    app = FastAPI()
    app.include_router(llm_requests.router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
        response = await client.get(f'/llm/requests/{follow_up}')
    assert response.status_code == 200
    assert response.json()['session_id'] == CHAT
