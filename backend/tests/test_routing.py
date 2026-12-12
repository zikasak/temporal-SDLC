"""Routing a change's criteria to the suite that can prove them, and the test author's
finding that a criterion has none."""
# Assertions read optional fields directly: a None there fails the test anyway.
# pyright: reportOptionalMemberAccess=false
import dataclasses
import json
import re
import tarfile
from pathlib import Path
from typing import cast

import pytest
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment

from app import docker_agents
from app.api_design.models import empty_api
from app.languages import get_language
from app.routing import activities
from app.routing.models import (
    ROUTING_ERROR, RequirementRoute, Seam, added_seams, judge_routes, read_seam,
)
from app.routing.parts import SERVICE_PART, ComponentPart
from app.test_generation.activities import read_unobservable

REQUIREMENT = {'category': 'functional', 'title': 'T', 'description': 'D', 'priority': 'must'}
BRIEF = {'requirements': [{**REQUIREMENT, 'id': 'FR-2'}, {**REQUIREMENT, 'id': 'FR-3'}],
         'requirements_document': '# Brief', 'retired': []}
CONTEXT = {'requirements': [], 'requirements_document': '# Contract', 'language': 'java',
           'api_design': empty_api(), 'brief': BRIEF,
           'repository': {'full_name': 'octo/hotel'}}
ROUTES = {'routes': [
    {'requirement_id': 'FR-2', 'route': 'contract', 'reason': 'POST /rooms, then GET.'},
    {'requirement_id': 'FR-3', 'route': 'unobservable', 'reason': '  Needs a merged\n pull request. '},
]}


@pytest.fixture
def session(tmp_path, monkeypatch):
    monkeypatch.setattr(activities, 'GENERATED_CODE_DIR', tmp_path)
    session_dir = tmp_path / 'session'
    for path, text in {
        'repository/Dockerfile': 'FROM eclipse-temurin',
        'repository/src/main/java/Rooms.java': 'SERVICE SOURCE',
        'repository/contract-tests/README.md': 'How the suite runs',
        'repository/.git/config': 'GIT DATA',
        'repository/target/rooms.jar': 'BUILD OUTPUT',
        'tests/suite/RoomsTest.java': 'NOT THE REPOSITORY',
    }.items():
        (session_dir / path).parent.mkdir(parents=True, exist_ok=True)
        (session_dir / path).write_text(text)
    return session_dir


def fake_docker(monkeypatch, routes, sent: dict):
    """Stands in for the Docker CLI and the external agent's filesystem only."""
    async def docker(*args, **kwargs):
        if args[0] == 'inspect':
            return json.dumps({'ExitCode': 0})
        if args[0] == 'cp' and args[1] == '-a':
            with tarfile.open(fileobj=kwargs['stdin']) as archive:
                sent.update({item.name: archive.extractfile(item).read().decode()
                             for item in archive.getmembers() if item.isfile()})
        if args[0] == 'cp' and args[1].endswith(':/workspace/routing/.') and routes is not None:
            (Path(args[2]) / 'routes.json').write_text(
                routes if isinstance(routes, str) else json.dumps(routes))
        return ''

    monkeypatch.setattr(docker_agents, 'docker', docker)


async def test_a_rejected_routing_is_routed_again_told_why_from_what_it_wrote(
        session, monkeypatch):
    from app.routing.models import RoutingRejected
    runs: list[dict] = []

    async def docker(*args, **kwargs):
        if args[0] == 'inspect':
            return json.dumps({'ExitCode': 0})
        if args[0] == 'cp' and args[1] == '-a':
            with tarfile.open(fileobj=kwargs['stdin']) as archive:
                runs.append({item.name: archive.extractfile(item).read().decode()
                             for item in archive.getmembers() if item.isfile()})
        if args[0] == 'cp' and args[1].endswith(':/workspace/routing/.'):
            output = Path(args[2])
            (output / 'routes.json').write_text(json.dumps(ROUTES))
            (output / 'parts/frontend/browser').mkdir(parents=True)
            (output / 'parts/frontend/browser/pages.json').write_text(f'run {len(runs)}')
            (output / 'repository').mkdir()
            (output / 'repository/stale.txt').write_text('NOT KEPT')
        return ''

    rejections = ['role=button[name="Architecture"] is present already']

    async def publish_components(*args):
        if rejections:
            raise RoutingRejected(rejections.pop())
        return []

    monkeypatch.setattr(docker_agents, 'docker', docker)
    monkeypatch.setattr(activities, 'publish_components', publish_components)
    result = await ActivityEnvironment().run(activities.route_requirements, 'session', CONTEXT)
    assert set(result['routes']) == {'FR-2', 'FR-3'}
    assert len(runs) == 2
    assert 'rejected' not in json.loads(runs[0]['input.json'])
    assert json.loads(runs[1]['input.json'])['rejected'] == (
        'role=button[name="Architecture"] is present already')
    # The second run starts from the routing the first wrote, with the repository afresh.
    assert runs[1]['routing/parts/frontend/browser/pages.json'] == 'run 1'
    assert 'routing/repository/stale.txt' not in runs[1]
    assert runs[1]['routing/repository/Dockerfile'] == 'FROM eclipse-temurin'

    # Rejected every time, the routing stops with the last reason.
    runs.clear()
    rejections[:] = ['third', 'second', 'first']
    with pytest.raises(ApplicationError, match='third') as raised:
        await ActivityEnvironment().run(activities.route_requirements, 'session', CONTEXT)
    assert raised.value.message == 'third'
    assert raised.value.type == ROUTING_ERROR and raised.value.non_retryable
    assert len(runs) == activities.ROUTING_ATTEMPTS == 3

    # Nor once another run as long as the last would not fit in the stage's time.
    runs.clear()
    rejections[:] = ['second', 'first']
    monkeypatch.setattr(activities, 'ROUTING_SECONDS', 0)
    with pytest.raises(ApplicationError, match='first'):
        await ActivityEnvironment().run(activities.route_requirements, 'session', CONTEXT)
    assert len(runs) == 1
    monkeypatch.setattr(activities, 'ROUTING_SECONDS', 85 * 60)

    # What the repository itself lacks is not routed again.
    runs.clear()

    async def unusable(*args):
        raise RuntimeError('no published page contract')

    monkeypatch.setattr(activities, 'publish_components', unusable)
    with pytest.raises(ApplicationError, match='no published page contract'):
        await ActivityEnvironment().run(activities.route_requirements, 'session', CONTEXT)
    assert len(runs) == 1


async def test_routing_reads_the_repository_and_returns_one_route_per_criterion(session, monkeypatch):
    sent: dict = {}
    fake_docker(monkeypatch, ROUTES, sent)
    result = await ActivityEnvironment().run(activities.route_requirements, 'session', CONTEXT)
    assert result == {'session_id': 'session', 'path': str(session / 'routing'), 'routes': {
        'FR-2': {'route': 'contract', 'reason': 'POST /rooms, then GET.'},
        'FR-3': {'route': 'unobservable', 'reason': 'Needs a merged pull request.'}},
        'parts': []}
    assert json.loads((session / 'routing/routes.json').read_text()) == result
    payload = json.loads(sent.pop('input.json'))
    assert payload['brief'] == BRIEF and payload['api_design']
    assert 'repository' not in payload and 'language' not in payload
    # The router sees the repository as it is, without its Git data or build output, and
    # nothing the delivery's authors wrote.
    assert {name: text for name, text in sent.items() if name.startswith('routing/')} == {
        'routing/repository/Dockerfile': 'FROM eclipse-temurin',
        'routing/repository/src/main/java/Rooms.java': 'SERVICE SOURCE',
        'routing/repository/contract-tests/README.md': 'How the suite runs'}


@pytest.mark.parametrize('routes, error', [
    (None, 'did not produce routes'),
    ('not json', 'not valid JSON'),
    ([], 'not a list of routes'),
    ({'routes': ROUTES['routes'][:1]}, 'without a route: FR-3'),
    ({'routes': [*ROUTES['routes'], ROUTES['routes'][0]]}, 'routed twice'),
    ({'routes': [*ROUTES['routes'], {**ROUTES['routes'][0], 'requirement_id': 'FR-9'}]},
     'does not have: FR-9'),
    ({'routes': [ROUTES['routes'][0], {**ROUTES['routes'][1], 'route': 'elsewhere'}]},
     'no valid route'),
    ({'routes': [ROUTES['routes'][0], {**ROUTES['routes'][1], 'route': 'component'}]},
     'names no seam module'),
    ({'routes': [ROUTES['routes'][0], {**ROUTES['routes'][1], 'reason': ' '}]}, 'no reason'),
    ({'routes': [ROUTES['routes'][0], {**ROUTES['routes'][1], 'covered_by': ['FR-9']}]},
     'other than other requirements of the brief'),
    ({'routes': [ROUTES['routes'][0], {**ROUTES['routes'][1], 'covered_by': ['FR-3']}]},
     'other than other requirements of the brief'),
    ({'routes': [{**ROUTES['routes'][1], 'requirement_id': 'FR-2'},
                 {**ROUTES['routes'][1], 'covered_by': ['FR-2']}]},
     'no suite observes either: FR-2'),
    # A criterion the code already meets stops the delivery: the routing says where.
    ({'routes': [ROUTES['routes'][0], {**ROUTES['routes'][1], 'route': 'already_met'}]},
     'already_met route of requirement FR-3 names no place of the code'),
    ({'routes': [ROUTES['routes'][0], {**ROUTES['routes'][1], 'route': 'already_met',
                                       'evidence': ['the rooms handler']}]},
     'already_met route of requirement FR-3 names no place of the code'),
    ({'routes': [{**ROUTES['routes'][0], 'route': 'already_met', 'evidence': ['src/A.java:3']},
                 {**ROUTES['routes'][1], 'covered_by': ['FR-2']}]},
     'no suite observes either: FR-2'),
])
async def test_an_unusable_routing_routes_nothing(session, monkeypatch, routes, error):
    fake_docker(monkeypatch, routes, {})
    with pytest.raises(ApplicationError, match=error):
        await ActivityEnvironment().run(activities.route_requirements, 'session', CONTEXT)
    assert not (session / 'routing/routes.json').exists()


async def test_an_unobservable_criterion_comes_with_what_the_routing_proposes_instead(
        session, monkeypatch):
    routes = {'routes': [
        ROUTES['routes'][0],
        {**ROUTES['routes'][1], 'suggestion': ' Closing\n a flow  signals it. ',
         'covered_by': ['FR-2', 'FR-2']}]}
    fake_docker(monkeypatch, routes, {})
    result = await ActivityEnvironment().run(activities.route_requirements, 'session', CONTEXT)
    assert result['routes']['FR-3'] == {
        'route': 'unobservable', 'reason': 'Needs a merged pull request.',
        'suggestion': 'Closing a flow signals it.', 'covered_by': ['FR-2']}


async def test_a_criterion_the_code_already_meets_comes_with_where(session, monkeypatch):
    routes = {'routes': [
        ROUTES['routes'][0],
        {'requirement_id': 'FR-3', 'route': 'already_met',
         'reason': 'Closing a room already marks it closed.',
         'evidence': [' src/main/java/Rooms.java:12-18 ', 'src/main/java/Rooms.java:12-18']}]}
    fake_docker(monkeypatch, routes, {})
    result = await ActivityEnvironment().run(activities.route_requirements, 'session', CONTEXT)
    assert result['routes']['FR-3'] == {
        'route': 'already_met', 'reason': 'Closing a room already marks it closed.',
        'evidence': ['src/main/java/Rooms.java:12-18']}


async def test_routing_needs_the_checkout_and_a_brief(session, monkeypatch):
    fake_docker(monkeypatch, ROUTES, {})
    with pytest.raises(ApplicationError, match='no requirements'):
        await ActivityEnvironment().run(activities.route_requirements, 'session',
                                        {**CONTEXT, 'brief': {**BRIEF, 'requirements': []}})
    with pytest.raises(ApplicationError, match='checkout is unavailable'):
        await ActivityEnvironment().run(activities.route_requirements, 'other', CONTEXT)


async def test_a_routing_model_without_credentials_says_how_to_fix_it(session, monkeypatch):
    fake_docker(monkeypatch, ROUTES, {})
    # No OpenAI endpoint is saved in Settings, unlike the fixture's stand-in.
    async def no_endpoint():
        return None

    monkeypatch.setattr(docker_agents, 'get_openai_endpoint', no_endpoint)

    async def settings(role):
        return docker_agents.ModelSettings(adapter='openai', model='gpt-test')

    monkeypatch.setattr(docker_agents, 'get_workflow_settings', settings)
    with pytest.raises(ApplicationError) as raised:
        await ActivityEnvironment().run(activities.route_requirements, 'session', CONTEXT)
    assert raised.value.type == ROUTING_ERROR and raised.value.non_retryable
    assert 'no OpenAI endpoint is set up in Settings' in raised.value.message
    assert 'choose another model for the Routing stage in Settings' in raised.value.message


def test_unobservable_criteria_are_named_with_their_reasons():
    routes: dict[str, RequirementRoute] = {
        f'FR-{number}': {'route': 'unobservable', 'reason': f'R{number}.', 'source': 'routing'}
        for number in range(2, 9)}
    routes['FR-1'] = {'route': 'contract', 'reason': 'GET /rooms.', 'source': 'routing'}
    status, error = judge_routes(routes)
    assert status == 'unobservable'
    assert error.startswith('The contract tests cannot observe 7 of the 8 acceptance criteria')
    assert 'FR-2: R2.; FR-3: R3.' in (error or '') and 'FR-6: R6.; 2 more' in (error or '')
    assert 'FR-7' not in (error or '')
    assert judge_routes({'FR-1': routes['FR-1']}) == ('routed', None)
    routes['FR-2']['suggestion'] = 'The client is called with the trace.'
    routes['FR-3']['covered_by'] = ['FR-1']
    error = judge_routes(routes)[1] or ''
    assert 'FR-2: R2. Proposed instead: "The client is called with the trace."; ' in error
    assert 'FR-3: R3. FR-1 already proves what can be observed of it, so it can be removed;' in error


def test_criteria_the_code_already_meets_stop_the_delivery_with_where_it_does():
    met: RequirementRoute = {'route': 'already_met', 'reason': 'Saving is disabled.',
                             'source': 'routing', 'evidence': ['frontend/src/Settings.tsx:162']}
    routes: dict[str, RequirementRoute] = {
        'FR-1': {'route': 'contract', 'reason': 'GET /rooms.', 'source': 'routing'},
        'FR-2': met}
    status, error = judge_routes(routes)
    assert status == 'already_met'
    assert (error or '').startswith(
        'The code as the repository holds it already meets 1 of the 2 acceptance criteria')
    assert 'FR-2: Saving is disabled. (frontend/src/Settings.tsx:162). Remove each' in (error or '')
    # With a criterion no suite observes beside it, the user is told of both.
    routes['FR-3'] = {'route': 'unobservable', 'reason': 'R3.', 'source': 'routing'}
    status, error = judge_routes(routes)
    assert status == 'unobservable'
    assert (error or '').startswith('The contract tests cannot observe 1 of the 3')
    assert 'already meets 1 of the 3 acceptance criteria' in (error or '')


def test_criteria_declined_at_a_seam_are_offered_a_new_routing():
    seam: Seam = {'module': 'app.flows', 'symbols': ['Flow.run']}
    status, error = judge_routes({'FR-1': {'route': 'unobservable', 'reason': 'No stub.',
                                           'source': 'tests', 'seam': seam}})
    assert status == 'unobservable'
    assert error.startswith('The test author found that its suite cannot observe 1 of the 1')
    assert 'Retry the tests to route them again' in (error or '')
    assert "HTTP API or a seam of its code shows" in (error or '')


def test_the_test_author_may_name_criteria_of_the_brief_instead_of_writing_a_suite(tmp_path):
    ids = ['FR-2', 'FR-3']
    # A suite without the file is published as usual.
    assert read_unobservable(ids, tmp_path) is None
    file = tmp_path / 'unobservable.json'
    file.write_text(json.dumps({'unobservable': [
        {'requirement_id': 'FR-3', 'reason': 'Needs a pull request.'}]}))
    assert read_unobservable(ids, tmp_path) == {'unobservable': [
        {'requirement_id': 'FR-3', 'reason': 'Needs a pull request.'}]}
    for content, error in [
        ('[]', 'names no criterion'), ('{"unobservable": []}', 'names no criterion'),
        ('nope', 'not valid JSON'),
        (json.dumps({'unobservable': [{'requirement_id': 'FR-9', 'reason': 'R'}]}),
         'does not have: FR-9'),
        (json.dumps({'unobservable': [{'requirement_id': 'FR-2', 'reason': ''}]}), 'no reason'),
    ]:
        file.write_text(content)
        with pytest.raises(RuntimeError, match=error):
            read_unobservable(ids, tmp_path)


# A Python service whose criterion FR-3 is observable only through its code.
SERVICE = '''class Rooms:
    def close(self, room: str, merged: bool) -> None:
        self._closed = merged

    def state(self, room: str) -> str:
        return "closed"
'''
STUB = '''class Rooms:
    def close(self, room: str, merged: bool) -> None:
        """Closes the room, whether its pull request was merged or not."""
        ...

    def state(self, room: str) -> str: ...
'''
RUNTIME = {'source_root': 'src', 'requirements': ['requirements.txt']}
COMPONENT_ROUTES = {'routes': [
    ROUTES['routes'][0],
    {'requirement_id': 'FR-3', 'route': 'component', 'reason': 'Close, then read the state.',
     'seam': {'module': 'service.rooms', 'symbols': ['Rooms.close', 'Rooms.state']}},
]}
PYTHON_CONTEXT = {**CONTEXT, 'language': 'python'}


@pytest.fixture
def python_session(session):
    for path, text in {'repository/src/service/rooms.py': SERVICE,
                       'repository/requirements.txt': 'temporalio\n'}.items():
        (session / path).parent.mkdir(parents=True, exist_ok=True)
        (session / path).write_text(text)
    return session


def fake_component_docker(monkeypatch, components: dict[str, str], runs: list,
                          routes=COMPONENT_ROUTES, conforms: bool = True):
    """Stands in for the Docker CLI, the agent's filesystem and stubtest's verdict."""
    async def docker(*args, **kwargs):
        if args[0] == 'inspect':
            return json.dumps({'ExitCode': 0})
        if args[0] == 'cp' and args[1].endswith(':/workspace/routing/.'):
            output = Path(args[2])
            (output / 'routes.json').write_text(json.dumps(routes))
            for path, text in components.items():
                (output / 'components' / path).parent.mkdir(parents=True, exist_ok=True)
                (output / 'components' / path).write_text(text)
        if args[0] == 'build' and '--iidfile' in args:
            context = Path(args[-1])
            runs.append({'build': args, 'files': sorted(
                item.relative_to(context).as_posix() for item in context.rglob('*')
                if item.is_file())})
            Path(args[args.index('--iidfile') + 1]).write_text('sha256:' + 'a' * 64)
        if args[0] == 'run':
            runs.append({'run': args})
            if not conforms:
                raise RuntimeError('Docker run failed: error: service.rooms.Rooms.close is '
                                   'inconsistent, stub parameter "merged" differs')
        return ''

    monkeypatch.setattr(docker_agents, 'docker', docker)


async def test_a_criterion_observable_at_a_seam_is_routed_there_with_its_checked_stubs(
        python_session, monkeypatch):
    runs: list = []
    fake_component_docker(monkeypatch, {'runtime.json': json.dumps(RUNTIME),
                                        'service/rooms.pyi': STUB}, runs)
    result = await ActivityEnvironment().run(activities.route_requirements, 'session',
                                             PYTHON_CONTEXT)
    assert result['routes']['FR-3'] == {
        'route': 'component', 'reason': 'Close, then read the state.',
        'seam': {'module': 'service.rooms', 'symbols': ['Rooms.close', 'Rooms.state']}}
    components = python_session / 'routing/components'
    assert result['components'] == str(components)
    assert (components / 'service/rooms.pyi').read_text() == STUB
    build, run = runs
    # The check sees the service's code, not its tests or contracts, and the stubs.
    assert {'repository/src/service/rooms.py', 'repository/requirements.txt',
            'components/service/rooms.pyi', 'Dockerfile', 'check.sh'} <= set(build['files'])
    assert not any(name.startswith('repository/contract-tests') for name in build['files'])
    assert 'SOURCE_ROOT=src' in build['build'] and 'REQUIREMENTS=requirements.txt' in build['build']
    assert '--network=none' in run['run'] and run['run'][-1] == 'service.rooms'


VALID = {'runtime.json': json.dumps(RUNTIME), 'service/rooms.pyi': STUB}


@pytest.mark.parametrize('components, published, conforms, error', [
    ({'service/rooms.pyi': STUB}, {}, True, 'no runtime.json'),
    ({**VALID, 'runtime.json': json.dumps({**RUNTIME, 'source_root': '../elsewhere'})}, {},
     True, 'not a path inside the repository'),
    ({**VALID, 'runtime.json': json.dumps({**RUNTIME, 'requirements': ['missing.txt']})}, {},
     True, 'missing.txt is not a file of the repository'),
    ({**VALID, 'service/rooms.pyi': STUB.replace('        ...\n',
                                                 '        self._closed = merged\n')},
     {}, True, 'more than a docstring'),
    ({**VALID, 'service/rooms.pyi': STUB + 'close = lambda room: None\n'}, {}, True,
     'holds no code'),
    ({**VALID, 'service/rooms.pyi': STUB.replace('def state', 'def status')}, {}, True,
     'does not define: Rooms.state'),
    (VALID, {'service/rooms.pyi': STUB.replace('str: ...', 'int: ...')}, True,
     'published stub service/rooms.pyi was changed'),
    (VALID, {'service/other.pyi': 'def other() -> None: ...\n'}, True, 'was removed'),
    (VALID, {}, False, 'does not match the code: error: service.rooms.Rooms.close'),
])
async def test_a_component_contract_that_is_not_a_checked_description_of_the_code_routes_nothing(
        python_session, monkeypatch, components, published, conforms, error):
    for path, text in published.items():
        file = python_session / 'repository/contracts/components' / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)
    fake_component_docker(monkeypatch, components, [], conforms=conforms)
    with pytest.raises(ApplicationError, match=error):
        await ActivityEnvironment().run(activities.route_requirements, 'session',
                                        PYTHON_CONTEXT)
    assert not (python_session / 'routing/routes.json').exists()
    assert not (python_session / 'routing/components').exists()


async def test_the_agent_extends_the_published_contract_and_is_told_how(
        python_session, monkeypatch):
    published = 'def opened(room: str) -> bool: ...\n'
    file = python_session / 'repository/contracts/components/service/rooms.pyi'
    file.parent.mkdir(parents=True)
    file.write_text(published)
    fake_component_docker(monkeypatch, {**VALID, 'service/rooms.pyi': published + STUB}, [])
    sent: dict = {}
    fake = docker_agents.docker

    async def docker(*args, **kwargs):
        if args[0] == 'cp' and args[1] == '-a':
            with tarfile.open(fileobj=kwargs['stdin']) as archive:
                sent.update({item.name: archive.extractfile(item).read().decode()
                             for item in archive.getmembers() if item.isfile()})
            return ''
        return await fake(*args, **kwargs)

    monkeypatch.setattr(docker_agents, 'docker', docker)
    result = await ActivityEnvironment().run(activities.route_requirements, 'session',
                                             PYTHON_CONTEXT)
    assert result['routes']['FR-3']['route'] == 'component'
    assert sent['routing/components/service/rooms.pyi'] == published
    assert 'Component contract (Python)' in json.loads(sent['language.json'])['components']


def test_a_language_without_component_contracts_routes_to_no_seam(tmp_path):
    language = dataclasses.replace(get_language('java'), component_contract=None)
    (tmp_path / 'routes.json').write_text(json.dumps(COMPONENT_ROUTES))
    with pytest.raises(RuntimeError, match='FR-3 has no valid route; the routes are '
                                           'contract, unobservable'):
        activities.read_output(tmp_path, ['FR-2', 'FR-3'], language,
                               [ComponentPart(SERVICE_PART, '.', language)])


JAVA_STUB = """package com.example.rooms;

import io.temporal.workflow.SignalMethod;
import io.temporal.workflow.WorkflowInterface;

/** A room's workflow. */
@WorkflowInterface
public interface RoomWorkflow {
    /** Closes the room, whether its pull request was merged or not. */
    @SignalMethod
    void close(boolean merged);

    String state();
}
"""
JAVA_ROUTES = {'routes': [
    ROUTES['routes'][0],
    {'requirement_id': 'FR-3', 'route': 'component', 'reason': 'Signal, then query.',
     'seam': {'module': 'com.example.rooms.RoomWorkflow',
              'symbols': ['RoomWorkflow.close', 'RoomWorkflow.state']}},
]}


@pytest.fixture
def java_session(session):
    (session / 'repository/service/pom.xml').parent.mkdir(parents=True)
    (session / 'repository/service/pom.xml').write_text('<project/>')
    return session


async def test_a_java_seam_is_routed_with_its_stubs_checked_against_the_compiled_code(
        java_session, monkeypatch):
    runs: list = []
    fake_component_docker(monkeypatch, {
        'runtime.json': json.dumps({'project': 'service'}),
        'com/example/rooms/RoomWorkflow.java': JAVA_STUB}, runs, routes=JAVA_ROUTES)
    sent: dict = {}
    fake = docker_agents.docker

    async def docker(*args, **kwargs):
        if args[0] == 'cp' and args[1] == '-a':
            with tarfile.open(fileobj=kwargs['stdin']) as archive:
                sent.update({item.name: archive.extractfile(item).read().decode()
                             for item in archive.getmembers() if item.isfile()})
            return ''
        return await fake(*args, **kwargs)

    monkeypatch.setattr(docker_agents, 'docker', docker)
    result = await ActivityEnvironment().run(activities.route_requirements, 'session', CONTEXT)
    assert result['routes']['FR-3']['seam']['module'] == 'com.example.rooms.RoomWorkflow'
    components = java_session / 'routing/components'
    assert (components / 'com/example/rooms/RoomWorkflow.java').read_text() == JAVA_STUB
    # The agent is told how to write Java stubs and gets the trusted tool to check them.
    assert 'Component contract (Java)' in json.loads(sent['language.json'])['components']
    assert sent['tools/Stubs.java'].startswith('// Trusted tool of Java component contracts')
    build, run = runs
    assert {'repository/service/pom.xml', 'components/com/example/rooms/RoomWorkflow.java',
            'Dockerfile', 'build.sh', 'check.sh', 'Stubs.java'} <= set(build['files'])
    assert 'PROJECT=service' in build['build']
    assert '--network=none' in run['run'] and run['run'][-1] == 'com.example.rooms.RoomWorkflow'


@pytest.mark.parametrize('components, error', [
    ({'runtime.json': json.dumps({'project': '.'}),
      'com/example/rooms/RoomWorkflow.java': JAVA_STUB}, 'project . is not a directory of the '
                                                         'repository with a pom.xml'),
    ({'runtime.json': json.dumps({'project': 'service'}),
      'com/example/rooms/RoomWorkflow.java': JAVA_STUB.replace(
          'void close(boolean merged);', 'void close(boolean merged) { }')},
     'the body of close is more than `;`'),
    ({'runtime.json': json.dumps({'project': 'service'}),
      'com/example/other/RoomWorkflow.java': JAVA_STUB}, 'its package is com.example.rooms, '
                                                         'but its path is that of '
                                                         'com.example.other'),
])
async def test_a_java_component_contract_that_is_no_description_of_the_code_routes_nothing(
        java_session, monkeypatch, components, error):
    fake_component_docker(monkeypatch, components, [], routes=JAVA_ROUTES)
    with pytest.raises(ApplicationError, match=re.escape(error)):
        await ActivityEnvironment().run(activities.route_requirements, 'session', CONTEXT)
    assert not (java_session / 'routing/components').exists()


def test_criteria_component_tests_prove_are_routed():
    routes = {'FR-1': {'route': 'contract', 'reason': 'GET /rooms.', 'source': 'routing'},
              'FR-2': {'route': 'component', 'reason': 'Signal, then query.', 'source': 'routing',
                       'seam': {'module': 'app.workflows', 'symbols': ['Flow.close']}}}
    assert judge_routes(routes) == ('routed', None)
    # A criterion no suite can observe is the stop the user has to act on first.
    routes['FR-3'] = {'route': 'unobservable', 'reason': 'R.', 'source': 'routing'}
    assert judge_routes(routes)[0] == 'unobservable'


# A seam the code does not have yet: `merged`, which the change adds first.
ADDED_STUB = STUB + '''
    def merged(self, room: str) -> None:
        """The room's pull request was merged."""
        ...
'''
ADDED_ROUTES = {'routes': [
    ROUTES['routes'][0],
    {'requirement_id': 'FR-3', 'route': 'component', 'reason': 'Merge, then read the state.',
     'seam': {'module': 'service.rooms', 'symbols': ['Rooms.merged', 'Rooms.state'],
              'added': ['Rooms.merged']}},
]}


async def test_a_seam_the_change_adds_first_is_routed_with_its_stubs_unchecked_until_added(
        python_session, monkeypatch):
    runs: list = []
    fake_component_docker(monkeypatch, {**VALID, 'service/rooms.pyi': ADDED_STUB}, runs,
                          routes=ADDED_ROUTES, conforms=False)
    result = await ActivityEnvironment().run(activities.route_requirements, 'session',
                                             PYTHON_CONTEXT)
    assert result['routes']['FR-3']['seam'] == {
        'module': 'service.rooms', 'symbols': ['Rooms.merged', 'Rooms.state'],
        'added': ['Rooms.merged']}
    assert added_seams(result['routes']) == {'service.rooms': ['Rooms.merged']}
    # The stubs are read and kept, but no code has the added symbols yet to check them by.
    assert (python_session / 'routing/components/service/rooms.pyi').read_text() == ADDED_STUB
    assert runs == []


@pytest.mark.parametrize('conforms', [True, False])
async def test_the_published_contract_is_checked_against_the_code_before_the_agent_extends_it(
        python_session, monkeypatch, conforms):
    for path, text in VALID.items():
        file = python_session / 'repository/contracts/components' / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)
    runs: list = []
    fake_component_docker(monkeypatch, VALID, runs, conforms=conforms)
    agent_ran = []
    fake = docker_agents.docker

    async def docker(*args, **kwargs):
        if args[0] == 'cp':
            agent_ran.append(args)
        return await fake(*args, **kwargs)

    monkeypatch.setattr(docker_agents, 'docker', docker)
    routing = ActivityEnvironment().run(activities.route_requirements, 'session',
                                        PYTHON_CONTEXT)
    if conforms:
        assert (await routing)['routes']['FR-3']['route'] == 'component'
        assert agent_ran
        # Then the contract the agent wrote is checked as before.
        assert len(runs) == 4
    else:
        with pytest.raises(ApplicationError) as raised:
            await routing
        # Said to be the repository's contract, which no routing again can mend.
        assert raised.value.type == ROUTING_ERROR and raised.value.non_retryable
        assert 'publishes in contracts/components/ no longer matches its code' in str(
            raised.value)
        assert 'Rooms.close' in str(raised.value)
        assert not agent_ran
        assert len(runs) == 2
    build, run = runs[:2]
    assert 'components/service/rooms.pyi' in build['files']
    assert run['run'][-1] == 'service.rooms'


@pytest.mark.parametrize('added, error', [
    (['Rooms.reopened'], 'does not define: Rooms.reopened'),
    ('Rooms.merged', 'names the symbols it adds other than as a list'),
    ([''], 'names the symbols it adds other than as a list'),
])
async def test_a_seam_the_change_adds_names_symbols_its_stub_declares(
        python_session, monkeypatch, added, error):
    routes = json.loads(json.dumps(ADDED_ROUTES))
    routes['routes'][1]['seam']['added'] = added
    fake_component_docker(monkeypatch, {**VALID, 'service/rooms.pyi': ADDED_STUB}, [],
                          routes=routes)
    with pytest.raises(ApplicationError, match=error):
        await ActivityEnvironment().run(activities.route_requirements, 'session',
                                        PYTHON_CONTEXT)


# A collaborator the seam's tests fake that the code lacks too, in another module.
ACTIVITIES_STUB = '''
async def pull_request_state(session_id: str) -> str:
    """Whether the session's pull request is open, merged or closed."""
    ...
'''
ELSEWHERE_ROUTES = {'routes': [
    ROUTES['routes'][0],
    {'requirement_id': 'FR-3', 'route': 'component', 'reason': 'Poll, then read the state.',
     'seam': {**ADDED_ROUTES['routes'][1]['seam'],
              'added_elsewhere': {'service.activities': ['pull_request_state']}}},
]}


async def test_a_seam_adds_the_collaborators_it_names_in_other_modules(
        python_session, monkeypatch):
    runs: list = []
    fake_component_docker(monkeypatch, {**VALID, 'service/rooms.pyi': ADDED_STUB,
                                        'service/activities.pyi': ACTIVITIES_STUB}, runs,
                          routes=ELSEWHERE_ROUTES, conforms=False)
    result = await ActivityEnvironment().run(activities.route_requirements, 'session',
                                             PYTHON_CONTEXT)
    assert result['routes']['FR-3']['seam']['added_elsewhere'] == {
        'service.activities': ['pull_request_state']}
    # The seam stage is asked to add them with the seam's own.
    assert added_seams(result['routes']) == {'service.rooms': ['Rooms.merged'],
                                             'service.activities': ['pull_request_state']}
    assert runs == []


@pytest.mark.parametrize('elsewhere, error', [
    ({'service.activities': ['pull_request_closed']},
     'adds symbols to service.activities its stub does not define: pull_request_closed'),
    ({'service.models': ['INTERVAL']}, 'module the component contract has no stub of'),
    ({'service.rooms': ['Rooms.merged']}, 'they belong in `added`'),
    (['pull_request_state'], 'other than as an object of modules'),
    ({'service.activities': 'pull_request_state'}, 'other than as an object of modules'),
])
async def test_a_seam_adds_to_other_modules_only_symbols_their_stubs_declare(
        python_session, monkeypatch, elsewhere, error):
    routes = json.loads(json.dumps(ELSEWHERE_ROUTES))
    routes['routes'][1]['seam']['added_elsewhere'] = elsewhere
    fake_component_docker(monkeypatch, {**VALID, 'service/rooms.pyi': ADDED_STUB,
                                        'service/activities.pyi': ACTIVITIES_STUB}, [],
                          routes=routes)
    with pytest.raises(ApplicationError, match=error):
        await ActivityEnvironment().run(activities.route_requirements, 'session',
                                        PYTHON_CONTEXT)


async def test_a_seam_naming_a_symbol_of_another_module_is_routed_again_told_where_it_is(
        python_session, monkeypatch):
    routes = json.loads(json.dumps(ELSEWHERE_ROUTES))
    # The symbol the seam adds to another module, listed among its own as well.
    routes['routes'][1]['seam']['symbols'].append('pull_request_state')
    runs: list = []
    fake_component_docker(monkeypatch, {**VALID, 'service/rooms.pyi': ADDED_STUB,
                                        'service/activities.pyi': ACTIVITIES_STUB}, runs,
                          routes=routes)
    contexts: list[dict] = []
    prepare = activities.prepare_routing

    def prepare_routing(language, session_dir, context, *args, **kwargs):
        contexts.append(context)
        return prepare(language, session_dir, context, *args, **kwargs)

    monkeypatch.setattr(activities, 'prepare_routing', prepare_routing)
    with pytest.raises(ApplicationError) as raised:
        await ActivityEnvironment().run(activities.route_requirements, 'session',
                                        PYTHON_CONTEXT)
    assert raised.value.message.startswith(
        'The seam of requirement FR-3 names symbols its stub does not define: '
        'pull_request_state. The stubs define pull_request_state in service.activities')
    assert '`added_elsewhere`' in raised.value.message
    # The agent, which can correct it, was told and ran again; it repeated the slip here.
    assert len(contexts) == activities.ROUTING_ATTEMPTS
    assert 'rejected' not in contexts[0]
    assert contexts[-1]['rejected'] == raised.value.message
    # No stub was checked against the code.
    assert runs == []


def test_the_seams_a_change_adds_are_collected_by_module():
    seam = {'module': 'app.workflows', 'symbols': ['Flow.close', 'Flow.state']}
    routes = {'FR-1': {'route': 'contract', 'reason': 'R.'},
              'FR-2': {'route': 'component', 'reason': 'R.', 'seam': seam},
              'FR-3': {'route': 'component', 'reason': 'R.',
                       'seam': {**seam, 'added': ['Flow.close']}},
              'FR-4': {'route': 'component', 'reason': 'R.',
                       'seam': {**seam, 'added': ['Flow.close', 'Flow.state']}}}
    assert added_seams(routes) == {'app.workflows': ['Flow.close', 'Flow.state']}
    assert added_seams({'FR-2': routes['FR-2']}) == {}
    # An empty list adds nothing, and is not kept.
    assert 'added' not in read_seam('FR-2', {**seam, 'added': []})
    assert 'added_elsewhere' not in read_seam('FR-2', {**seam, 'added_elsewhere': {}})
    # Symbols added to other modules are collected under theirs, a part's after the part.
    routes['FR-5'] = {'route': 'component', 'reason': 'R.', 'seam': {
        **seam, 'added_elsewhere': {'app.activities': ['state', 'state'], 'app.models': ['X']}}}
    routes['FR-6'] = {'route': 'component', 'reason': 'R.', 'seam': {
        'part': 'frontend', 'module': 'src/Flows', 'symbols': ['Flow'],
        'added_elsewhere': {'src/api': ['fetchFlow']}}}
    assert read_seam('FR-5', routes['FR-5']['seam']).get('added_elsewhere') == {
        'app.activities': ['state'], 'app.models': ['X']}
    assert added_seams(routes) == {'app.workflows': ['Flow.close', 'Flow.state'],
                                   'app.activities': ['state'], 'app.models': ['X'],
                                   'frontend/src/api': ['fetchFlow']}


# A web client beside the Python service: criteria about it are observed at its own code.
FRONTEND = {
    'repository/frontend/package.json': json.dumps({'devDependencies': {'typescript': '^5'}}),
    'repository/frontend/package-lock.json': '{}',
    'repository/frontend/tsconfig.json': '{}',
    'repository/frontend/src/github.ts': 'export function createGitHubApp() {}',
    'repository/frontend/node_modules/typescript/package.json': '{}',
}
GITHUB_STUB = ('/** Subscribes the app to pull_request events. */\n'
               'export declare function createGitHubApp(name: string, organization: string): '
               'void;\n')
PART_CONTRACT = {'parts/frontend/components/runtime.json': json.dumps({'project': 'frontend'}),
                 'parts/frontend/components/src/github.d.ts': GITHUB_STUB}
PART_SEAM = {'part': 'frontend', 'module': 'src/github', 'symbols': ['createGitHubApp']}
PART_ROUTES = {'routes': [
    ROUTES['routes'][0],
    {'requirement_id': 'FR-3', 'route': 'component', 'reason': 'Read the posted manifest.',
     'seam': PART_SEAM},
]}


@pytest.fixture
def frontend_session(python_session):
    for path, text in FRONTEND.items():
        (python_session / path).parent.mkdir(parents=True, exist_ok=True)
        (python_session / path).write_text(text)
    return python_session


def fake_part_docker(monkeypatch, components, runs, sent, routes=PART_ROUTES):
    fake_component_docker(monkeypatch, {}, runs, routes=routes)
    fake = docker_agents.docker

    async def docker(*args, **kwargs):
        if args[0] == 'cp' and args[1] == '-a':
            with tarfile.open(fileobj=kwargs['stdin']) as archive:
                sent.update({item.name: archive.extractfile(item).read().decode()
                             for item in archive.getmembers() if item.isfile()})
            return ''
        result = await fake(*args, **kwargs)
        if args[0] == 'cp' and args[1].endswith(':/workspace/routing/.'):
            for path, text in components.items():
                (Path(args[2]) / path).parent.mkdir(parents=True, exist_ok=True)
                (Path(args[2]) / path).write_text(text)
        return result

    monkeypatch.setattr(docker_agents, 'docker', docker)


async def test_a_criterion_of_another_part_is_routed_to_its_seam(frontend_session, monkeypatch):
    published = 'export declare function takeAppReturn(): null;\n'
    file = frontend_session / 'repository/contracts/parts/frontend/components/src/app.d.ts'
    file.parent.mkdir(parents=True)
    file.write_text(published)
    runs: list = []
    sent: dict = {}
    fake_part_docker(monkeypatch, {**PART_CONTRACT,
                                   'parts/frontend/components/src/app.d.ts': published},
                     runs, sent)
    result = await ActivityEnvironment().run(activities.route_requirements, 'session',
                                             PYTHON_CONTEXT)
    # The router is told of the part, how to write its contract and how to check it, and
    # gets the part's published contract, but not its installed dependencies.
    assert json.loads(sent['input.json'])['parts'] == [
        {'name': 'service', 'root': '.', 'language': 'Python (FastAPI)'},
        {'name': 'frontend', 'root': 'frontend', 'language': 'TypeScript'}]
    language = json.loads(sent['language.json'])
    assert 'Component contract (Python)' in language['components']
    assert language['part_components']['typescript'].startswith(
        'Component contract (TypeScript) of a part')
    assert sent['tools/check.mjs'].startswith('// Trusted tool of TypeScript component')
    assert sent['routing/parts/frontend/components/src/app.d.ts'] == published
    assert 'routing/repository/frontend/src/github.ts' in sent
    assert not any('node_modules' in name for name in sent)
    # The part's contract is checked against its code and kept beside the routing.
    build, run = runs
    assert {'Dockerfile', 'check.mjs', 'check.sh', 'components/runtime.json',
            'components/src/github.d.ts', 'repository/frontend/src/github.ts',
            'repository/frontend/package-lock.json'} <= set(build['files'])
    assert 'PROJECT=frontend' in build['build']
    assert '--network=none' in run['run'] and run['run'][-1] == 'src/github'
    kept = frontend_session / 'routing/parts/frontend/components'
    assert (kept / 'src/github.d.ts').read_text() == GITHUB_STUB
    # The criterion is routed to the part's seam, and the routing names the part, which
    # the stages after it read from its routes.
    assert result['routes']['FR-3'] == {
        'route': 'component', 'reason': 'Read the posted manifest.',
        'seam': {'part': 'frontend', 'module': 'src/github', 'symbols': ['createGitHubApp']}}
    assert result['parts'] == [{'name': 'frontend', 'root': 'frontend',
                                'language': 'typescript'}]
    assert 'components' not in result
    assert json.loads((frontend_session / 'routing/routes.json').read_text()) == result
    assert judge_routes({key: cast(RequirementRoute, {**value, 'source': 'routing'})
                         for key, value in result['routes'].items()})[0] == 'routed'


async def test_a_seam_a_part_adds_first_is_kept_unchecked(frontend_session, monkeypatch):
    runs: list = []
    routes = json.loads(json.dumps(PART_ROUTES))
    routes['routes'][1]['seam'] = {'part': 'frontend', 'module': 'src/Flows',
                                   'symbols': ['sessionAttention'],
                                   'added': ['sessionAttention']}
    stub = ('export declare function sessionAttention(flow: unknown, body: unknown): '
            'string[];\n')
    fake_part_docker(monkeypatch, {
        'parts/frontend/components/runtime.json': json.dumps({'project': 'frontend'}),
        'parts/frontend/components/src/Flows.d.ts': stub}, runs, {}, routes=routes)
    result = await ActivityEnvironment().run(activities.route_requirements, 'session',
                                             PYTHON_CONTEXT)
    assert runs == []
    assert (frontend_session / 'routing/parts/frontend/components/src/Flows.d.ts'
            ).read_text() == stub
    assert result['routes']['FR-3']['route'] == 'component'
    # The seam is added first, named after its part.
    assert added_seams(result['routes']) == {'frontend/src/Flows': ['sessionAttention']}


@pytest.mark.parametrize('seam, components, error', [
    ({**PART_SEAM, 'part': 'backend'}, PART_CONTRACT,
     'names a part the repository does not have: backend; its other parts are frontend'),
    (PART_SEAM, {**PART_CONTRACT, 'parts/frontend/components/runtime.json': json.dumps(
        {'project': '.'})}, 'part frontend is unusable: The component contract\'s '
                            'runtime.json is unusable: project . is not a TypeScript project'),
    (PART_SEAM, {**PART_CONTRACT, 'parts/frontend/components/src/github.d.ts':
                 'export declare function createGitHubApp(): void { }\n'},
     'part frontend is unusable: The stub src/github.d.ts is not a stub'),
    ({**PART_SEAM, 'symbols': ['takeAppReturn']}, PART_CONTRACT,
     'names symbols its stub does not define: takeAppReturn'),
    # A seam of the part with its stubs where the service's belong.
    (PART_SEAM, {'components/runtime.json': json.dumps({'project': 'frontend'}),
                 'components/src/github.d.ts': GITHUB_STUB},
     'part frontend is unusable: The component contract has no runtime.json'),
])
async def test_a_part_seam_needs_a_checked_contract_of_that_part(
        frontend_session, monkeypatch, seam, components, error):
    routes = json.loads(json.dumps(PART_ROUTES))
    routes['routes'][1]['seam'] = seam
    fake_part_docker(monkeypatch, components, [], {}, routes=routes)
    with pytest.raises(ApplicationError, match=re.escape(error)):
        await ActivityEnvironment().run(activities.route_requirements, 'session',
                                        PYTHON_CONTEXT)
    assert not (frontend_session / 'routing/parts').exists()


SETTINGS_SEAM = {'part': 'frontend', 'module': 'src/Settings', 'symbols': ['default']}
SETTINGS_STUB = ('/** The settings page. */\n'
                 'declare function Settings(): unknown;\n'
                 'export default Settings;\n')


async def test_a_stub_the_host_refuses_is_routed_again_told_why(frontend_session,
                                                                monkeypatch):
    routes = json.loads(json.dumps(PART_ROUTES))
    routes['routes'][1]['seam'] = SETTINGS_SEAM
    # The default export written as tsc declares it, which needs a body where it is checked.
    components = {**PART_CONTRACT, 'parts/frontend/components/src/Settings.d.ts':
                  'export default function Settings(): unknown;\n'}
    runs: list = []
    fake_part_docker(monkeypatch, components, runs, {}, routes=routes)
    contexts: list[dict] = []
    prepare = activities.prepare_routing

    def prepare_routing(language, session_dir, context, *args, **kwargs):
        contexts.append(context)
        if len(contexts) == 2:
            # The agent, told why, corrects the stub.
            components['parts/frontend/components/src/Settings.d.ts'] = SETTINGS_STUB
        return prepare(language, session_dir, context, *args, **kwargs)

    monkeypatch.setattr(activities, 'prepare_routing', prepare_routing)
    result = await ActivityEnvironment().run(activities.route_requirements, 'session',
                                             PYTHON_CONTEXT)
    assert len(contexts) == 2
    assert contexts[1]['rejected'].startswith(
        'The component contract of part frontend is unusable: The stub src/Settings.d.ts is '
        'not a stub: line 1: a stub declares its default '
        'export as `declare function Name(…): T;`')
    assert result['routes']['FR-3']['seam'] == SETTINGS_SEAM
    assert (frontend_session / 'routing/parts/frontend/components/src/Settings.d.ts'
            ).read_text() == SETTINGS_STUB
    # The corrected contract, and only it, is checked against the code.
    assert [run['run'][-2:] for run in runs if 'run' in run] == [('src/Settings', 'src/github')]


async def test_a_repository_without_other_parts_is_routed_as_before(python_session, monkeypatch):
    sent: dict = {}
    fake_part_docker(monkeypatch, PART_CONTRACT, [], sent)
    with pytest.raises(ApplicationError, match='names a part the repository does not have: '
                                               'frontend; its other parts are none'):
        await ActivityEnvironment().run(activities.route_requirements, 'session',
                                        PYTHON_CONTEXT)
    assert 'parts' not in json.loads(sent['input.json'])
    assert 'part_components' not in json.loads(sent['language.json'])


def test_the_router_is_told_of_the_other_parts_only_when_the_repository_has_them(tmp_path):
    from app.routing import agent
    service = {'label': 'Python (FastAPI)', 'components': 'Component contract (Python).'}
    assert '"part"' not in agent.prompt(service)
    assert 'other parts beside the service' not in agent.prompt(service)
    with_parts = agent.prompt({**service, 'part_components': {
        'typescript': 'Component contract (TypeScript) of a part.'}})
    assert 'other parts beside the service' in with_parts
    assert 'Component contract (Python).' in with_parts
    assert 'Component contract (TypeScript) of a part.' in with_parts
    assert '"seam": {"part": "…", "module"' in with_parts
    # A part's seam needs stubs of that part.
    (tmp_path / 'routes.json').write_text(json.dumps(PART_ROUTES))
    (tmp_path / 'components').mkdir()
    (tmp_path / 'components/app.pyi').write_text('x: int\n')
    with pytest.raises(RuntimeError, match='parts/frontend/components/ holds no stub'):
        agent.validate_completion(tmp_path)
    (tmp_path / 'parts/frontend/components/src').mkdir(parents=True)
    (tmp_path / 'parts/frontend/components/src/github.d.ts').write_text(GITHUB_STUB)
    agent.validate_completion(tmp_path)


def test_the_router_is_told_while_it_runs_of_elements_its_page_contract_does_not_declare(
        tmp_path):
    from app.routing import agent
    entry = '/?mode=onboarding'
    roles = [{'testid': 'spoiler'}, {'role': 'button', 'name': 'Show'}]
    (tmp_path / 'routes.json').write_text(json.dumps({'routes': [
        {'requirement_id': 'FR-1', 'route': 'browser', 'reason': 'Shown on tap.',
         'page': {'part': 'frontend', 'entry': entry, 'viewports': ['phone'],
                  'roles': roles, 'added': [roles[0]]}}]}))
    browser = tmp_path / 'parts/frontend/browser'
    browser.mkdir(parents=True)
    (browser / 'viewports.json').write_text(json.dumps(
        {'phone': {'width': 390, 'height': 844, 'input': 'touch'}}))
    page = {'entry': entry, 'elements': [{'role': 'button', 'name': 'Show'}]}
    (browser / 'pages.json').write_text(json.dumps({'pages': [page]}))
    with pytest.raises(RuntimeError, match='does not declare: testid=spoiler'):
        agent.validate_completion(tmp_path)
    # The host rejects it with its own message once no feedback is left.
    agent.validate_final(tmp_path)
    page['actions'] = [{'target': {'role': 'button', 'name': 'Show'}, 'input': 'tap',
                        'shows': [{'testid': 'spoiler'}]}]
    (browser / 'pages.json').write_text(json.dumps({'pages': [page]}))
    agent.validate_completion(tmp_path)
    (browser / 'pages.json').write_text(json.dumps({'pages': [{**page, 'entry': '/'}]}))
    with pytest.raises(RuntimeError, match='is not in parts/frontend/browser/pages.json'):
        agent.validate_completion(tmp_path)
    # A page shown only at other viewports, such as a desktop window's.
    (browser / 'pages.json').write_text(json.dumps({'pages': [{**page,
                                                                'viewports': ['desktop']}]}))
    with pytest.raises(RuntimeError, match='is not shown at: phone; the page lists only desktop'):
        agent.validate_completion(tmp_path)
    (browser / 'pages.json').write_text(json.dumps({'pages': [page]}))

    # A page the routes never open, declaring a toggle the change adds: the host would
    # look for it in today's client. Its published elements need no route.
    published = tmp_path / 'repository/contracts/parts/frontend/browser'
    published.mkdir(parents=True)
    old_page = {'entry': '/?mode=api-design', 'elements': [{'role': 'heading'}]}
    (published / 'pages.json').write_text(json.dumps({'pages': [old_page]}))
    new_page = {**old_page, 'elements': [{'role': 'heading'}, {'testid': 'api-toggle'}]}
    (browser / 'pages.json').write_text(json.dumps({'pages': [page, new_page]}))
    with pytest.raises(RuntimeError, match=re.escape(
            'no route uses: page /?mode=api-design: testid=api-toggle')):
        agent.validate_completion(tmp_path)
    (browser / 'pages.json').write_text(json.dumps({'pages': [page, old_page]}))
    agent.validate_completion(tmp_path)

    # A published page restricted to some viewports, which the host refuses: told while
    # it runs, with the entry its view gets a page of its own at.
    narrow = {**old_page, 'viewports': ['phone']}
    (browser / 'pages.json').write_text(json.dumps({'pages': [page, narrow]}))
    with pytest.raises(RuntimeError, match=re.escape(
            'Page /?mode=api-design of parts/frontend/browser/pages.json lost published '
            'viewports')) as raised:
        agent.validate_completion(tmp_path)
    assert 'such as /?mode=api-design#narrow' in str(raised.value)
    (browser / 'pages.json').write_text(json.dumps({'pages': [
        page, old_page, {**narrow, 'entry': '/?mode=api-design#narrow'}]}))
    with pytest.raises(RuntimeError, match=re.escape(
            'no route uses: page /?mode=api-design#narrow')):
        agent.validate_completion(tmp_path)


def test_a_mismatch_names_the_differing_symbols_first_and_what_a_stub_lacks_before_the_rest():
    from app.routing.components import describe_differences
    output = '\n'.join([
        'app.models.State.__init__ is inconsistent, stub parameter "queue" differs from '
        'runtime parameter "parts"',
        'app.models.State.__init__ is inconsistent, stub does not have parameter "pending"',
        "app.models.State.__match_args__ variable differs from runtime type tuple["
        + ', '.join(f"Literal['field_{n}']" for n in range(200)) + ']',
        'app.workflows.Flow.finalize is inconsistent, stub does not have parameter "force"',
    ])
    message = describe_differences(output)
    assert message.startswith('2 symbol(s) differ: app.models.State.__init__, '
                              'app.workflows.Flow.finalize. ')
    # A lacking parameter shifts the later ones, which then only look renamed.
    assert message.index('does not have parameter "pending"') < message.index('differs from')
    assert '__match_args__' not in message
    # Output of no known format is kept, its end when too long.
    assert describe_differences('x' * 5000 + 'the end').endswith('the end')


def test_validate_completion_rejects_placeholder_and_unstubbed_collaborators(tmp_path):
    import shutil
    from app.languages.python.components import MAKE_STUB, STUB_PLACEHOLDER
    from app.routing import agent

    routing = tmp_path / 'routing'
    tools = tmp_path / 'tools'
    tools.mkdir()
    shutil.copy2(MAKE_STUB, tools / 'make_stub.py')
    for path, text in {
        'repository/src/service/store.py': 'def save(name: str) -> None:\n    pass\n',
        'repository/src/service/rooms.py': (
            'from service.store import save\n\n\n'
            'class Rooms:\n'
            '    def close(self, room: str) -> None:\n'
            '        save(room)\n'
        ),
        'components/runtime.json': json.dumps(RUNTIME),
        'components/service/rooms.pyi': (
            'class Rooms:\n'
            '    def close(self, room: str) -> None:\n'
            f'        """{STUB_PLACEHOLDER}"""\n        ...\n'
        ),
        'routes.json': json.dumps({'routes': [
            {'requirement_id': 'FR-3', 'route': 'component', 'reason': 'Close it.',
             'seam': {'module': 'service.rooms', 'symbols': ['Rooms.close']}},
        ]}),
    }.items():
        (routing / path).parent.mkdir(parents=True, exist_ok=True)
        (routing / path).write_text(text)

    with pytest.raises(RuntimeError, match='placeholder docstrings'):
        agent.validate_completion(routing)

    stub = routing / 'components/service/rooms.pyi'
    stub.write_text(stub.read_text().replace(STUB_PLACEHOLDER, 'Closes the room.'))
    with pytest.raises(RuntimeError, match='service.rooms.save'):
        agent.validate_completion(routing)

    stub.write_text('from service.store import save as save\n' + stub.read_text())
    (routing / 'components/service/store.pyi').write_text(
        'def save(name: str) -> None:\n    """Saves the room."""\n    ...\n')
    agent.validate_completion(routing)


async def test_host_stubs_the_collaborators_a_promoted_python_seam_reaches(
        python_session, monkeypatch):
    published = (
        'class Rooms:\n'
        '    def close(self, room: str, merged: bool) -> None:\n'
        '        """Closes the room."""\n        ...\n'
    )
    for path, text in {
        'repository/src/service/store.py': 'def save(room: str) -> None:\n    pass\n',
        'repository/src/service/rooms.py': (
            'from service.store import save\n\n\n'
            'class Rooms:\n'
            '    def close(self, room: str, merged: bool) -> None:\n'
            '        save(room)\n'
        ),
        'repository/contracts/components/runtime.json': json.dumps(RUNTIME),
        'repository/contracts/components/service/rooms.pyi': published,
    }.items():
        (python_session / path).parent.mkdir(parents=True, exist_ok=True)
        (python_session / path).write_text(text)
    routes = {'routes': [
        ROUTES['routes'][0],
        {'requirement_id': 'FR-3', 'route': 'component', 'reason': 'Close it.',
         'seam': {'module': 'service.rooms', 'symbols': ['Rooms.close']}},
    ]}
    runs: list = []
    fake_component_docker(monkeypatch, {'runtime.json': json.dumps(RUNTIME),
                                        'service/rooms.pyi': published}, runs, routes=routes)
    result = await ActivityEnvironment().run(activities.route_requirements, 'session',
                                             PYTHON_CONTEXT)
    # The agent left `save` out: the host stubbed it, where the code looks it up and
    # where it is defined, and checked the contract against the code with it.
    assert result['routes']['FR-3']['route'] == 'component'
    components = python_session / 'routing/components'
    rooms = (components / 'service/rooms.pyi').read_text()
    assert rooms.startswith(published)
    assert 'from service.store import save as save' in rooms
    assert 'def save(room: str) -> None' in (components / 'service/store.pyi').read_text()
    checked = [run['run'] for run in runs if 'run' in run][-1]
    assert {'service.rooms', 'service.store'} <= set(checked)


async def test_host_leaves_unrouted_published_symbols_to_the_published_contract(
        python_session, monkeypatch):
    # The host checks from its baseline copy, which holds no contracts/: the published
    # stubs are read from the checkout, so a published symbol no route names is not
    # taken for a new one and held to the collaborators it reaches.
    published = (
        'class Rooms:\n'
        '    def close(self, room: str, merged: bool) -> None:\n'
        '        """Closes the room."""\n        ...\n\n'
        '    def state(self, room: str) -> str:\n'
        '        """The state of the room."""\n        ...\n'
    )
    for path, text in {
        'repository/src/service/store.py': 'def save(room: str) -> None:\n    pass\n',
        'repository/src/service/rooms.py': (
            'from service.store import save\n\n\n'
            'class Rooms:\n'
            '    def close(self, room: str, merged: bool) -> None:\n'
            '        save(room)\n\n'
            '    def state(self, room: str) -> str:\n'
            '        return "closed"\n'
        ),
        'repository/contracts/components/runtime.json': json.dumps(RUNTIME),
        'repository/contracts/components/service/rooms.pyi': published,
    }.items():
        (python_session / path).parent.mkdir(parents=True, exist_ok=True)
        (python_session / path).write_text(text)
    routes = {'routes': [
        ROUTES['routes'][0],
        {'requirement_id': 'FR-3', 'route': 'component', 'reason': 'Read the state.',
         'seam': {'module': 'service.rooms', 'symbols': ['Rooms.state']}},
    ]}
    fake_component_docker(monkeypatch, {'runtime.json': json.dumps(RUNTIME),
                                        'service/rooms.pyi': published}, [], routes=routes)
    result = await ActivityEnvironment().run(activities.route_requirements, 'session',
                                             PYTHON_CONTEXT)
    assert result['routes']['FR-3']['route'] == 'component'
