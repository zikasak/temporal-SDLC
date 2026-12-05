"""The author of the repository's own unit tests: what it is shown and what is taken back,
and the trusted tool that stubs the sources it never sees."""
# Assertions read optional fields directly: a None there fails the test anyway.
# pyright: reportOptionalMemberAccess=false
import ast
import json
import os
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest
from temporalio.testing import ActivityEnvironment

from app import docker_agents
from app.unit_tests import activities, agent

TOOLS = Path(activities.__file__).parent / 'tools'
TYPESCRIPT = (Path(activities.__file__).parents[1]
              / 'languages/typescript/static_check/node_modules/typescript')


def _write(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)


@pytest.mark.parametrize('brief', [False, True])
async def test_the_author_sees_tests_configuration_and_stubs_and_publishes_only_tests(
        tmp_path, monkeypatch, brief):
    monkeypatch.setattr(activities, 'GENERATED_CODE_DIR', tmp_path)
    session = tmp_path / 'session'
    _write(session / 'repository', {
        'pom.xml': 'project pom', '.sdlc/checks.sh': 'mvn test', 'README.md': 'readme',
        'src/main/java/Orders.java': 'class Orders { int total() { return 42; } }',
        'src/main/resources/application.yaml': 'secret: setting',
        'src/test/java/OrdersTest.java': 'old test',
        'frontend/package.json': '{}', 'frontend/src/App.tsx': 'export const App = 1;',
        'frontend/src/App.test.tsx': 'old frontend test',
        'contract-tests/pom.xml': 'contract tests', 'contracts/api.json': 'contract'})
    # The code as its author changed it, which the stubs are made of: the checkout's
    # files but its tests, as that author publishes them.
    _write(session / 'implementation/service', {
        'pom.xml': 'changed pom', '.sdlc/checks.sh': 'mvn test', 'README.md': 'readme',
        'src/main/java/Orders.java': 'class Orders { int sum() {} }',
        'src/main/resources/application.yaml': 'secret: setting',
        'frontend/package.json': '{}', 'frontend/src/App.tsx': 'export const App = 1;'})
    tool_inputs: dict[str, str] = {}

    async def run_tool(role, session_id, workspace, command, report, log_path, **kwargs):
        tool_inputs.update({item.relative_to(workspace).as_posix(): item.read_text()
                            for item in workspace.rglob('*') if item.is_file()
                            and item.relative_to(workspace).parts[0] == 'repository'})
        return json.dumps({'stubs': {
            'src/main/java/Orders.java': 'class Orders { int sum() { throw null; } }',
            # Never written: not a source the author may be shown a stub of.
            '../outside.java': 'x', 'src/test/java/OrdersTest.java': 'a test'}})

    sent: dict[str, str] = {}

    async def docker(*args, **kwargs):
        if args[0] == 'inspect':
            return json.dumps({'ExitCode': 0})
        if args[0] == 'cp' and args[1] == '-a':
            with tarfile.open(fileobj=kwargs['stdin']) as archive:
                sent.update({item.name: archive.extractfile(item).read().decode()
                             for item in archive.getmembers() if item.isfile()})
        if args[0] == 'cp' and args[1].endswith(':/workspace/repository/.'):
            output = Path(args[2])
            for name, text in sent.items():
                if name.startswith('repository/'):
                    (output / name.removeprefix('repository/')).parent.mkdir(
                        parents=True, exist_ok=True)
                    (output / name.removeprefix('repository/')).write_text(text)
            # The author changes a test, and tries to change the code and its config.
            (output / 'src/test/java/OrdersTest.java').write_text('new test')
            (output / 'src/main/java/Orders.java').write_text('rewritten code')
            (output / 'pom.xml').write_text('rewritten pom')
        return ''

    monkeypatch.setattr(activities.docker_agents, 'run_tool', run_tool)
    monkeypatch.setattr(docker_agents, 'docker', docker)
    context = {'requirements': [], 'language': 'java',
               'repository': {'full_name': 'octocat/project', 'branch': 'main'},
               **({'brief': {'requirements': [], 'requirements_document': 'Test it.'}}
                  if brief else {'repair': {'attempt': 1, 'instructions': 'Fix the test.',
                                            'checks': 'FAILED OrdersTest'}})}
    result = await ActivityEnvironment().run(activities.write_unit_tests, 'session', context)

    # The stub tool reads the code as its author left it, never a test.
    assert tool_inputs == {'repository/src/main/java/Orders.java': 'class Orders { int sum() {} }',
                           'repository/frontend/src/App.tsx': 'export const App = 1;'}
    inputs = json.loads(sent.pop('input.json'))
    sent.pop('language.json'), sent.pop('llm-settings.json')
    # The author sees the tests, the configuration and the stubs; never a source, a
    # resource, the contract tests or the published contract.
    assert sent == {
        'repository/src/test/java/OrdersTest.java': 'old test',
        'repository/frontend/src/App.test.tsx': 'old frontend test',
        'repository/pom.xml': 'changed pom', 'repository/.sdlc/checks.sh': 'mvn test',
        'repository/frontend/package.json': '{}',
        'repository/src/main/java/Orders.java': 'class Orders { int sum() { throw null; } }'}
    # It knows what exists that it cannot read.
    assert inputs['sources_without_stubs'] == ['README.md', 'frontend/src/App.tsx',
                                               'src/main/resources/application.yaml']
    # Only unit test files are taken back.
    published = Path(result['path'])
    assert {item.relative_to(published).as_posix(): item.read_text()
            for item in published.rglob('*') if item.is_file()} == {
        'src/test/java/OrdersTest.java': 'new test',
        'frontend/src/App.test.tsx': 'old frontend test'}
    assert result['changed'] == ['src/test/java/OrdersTest.java']


@pytest.mark.parametrize('inputs, expected', [
    ({'brief': {'requirements': []}}, agent.BRIEF_PROMPT),
    ({'brief': {'requirements': []}, 'repair': {'checks': 'x'}}, agent.REPAIR_PROMPT),
    ({'repair': {'review': {'findings': []}}}, agent.REVIEW_PROMPT),
])
def test_the_author_is_told_its_task(inputs, expected):
    assert agent.task_prompt(inputs) == expected


# The trusted stub tool, run as the agent image runs it.

def _stub(tmp_path: Path, files: dict[str, str]) -> dict:
    repository = tmp_path / 'repository'
    _write(repository, files)
    report = tmp_path / 'report.json'
    env = {**os.environ, 'TYPESCRIPT': str(TYPESCRIPT)}
    subprocess.run(['python3', str(TOOLS / 'unit_stubs.py'), str(repository), str(report)],
                   check=True, env=env, capture_output=True, timeout=300)
    return json.loads(report.read_text())


PYTHON_SOURCE = '''"""Orders."""
import os
from dataclasses import dataclass, field

LIMIT = 10
PATH = os.environ.get("ORDERS", "/orders")


@dataclass
class Order:
    """An order."""
    lines: list[int] = field(default_factory=list)

    def total(self, discount: int = 0) -> int:
        """The sum of its lines, less `discount`."""
        secret = sum(self.lines)
        return secret - discount


print("loaded")
'''


def test_python_sources_keep_their_declarations_and_lose_every_body(tmp_path):
    report = _stub(tmp_path, {'app/orders.py': PYTHON_SOURCE})
    stub = report['stubs']['app/orders.py']
    ast.parse(stub)
    assert 'def total(self, discount: int = 0) -> int:' in stub
    assert 'The sum of its lines, less `discount`.' in stub
    assert 'lines: list[int] = field(default_factory=list)' in stub and 'LIMIT = 10' in stub
    for code in ('secret', 'os.environ', 'print('):
        assert code not in stub


JAVA_SOURCE = '''package com.example;

import java.util.List;

/** Orders of a customer. */
public class Orders extends Base {
    public static final String NAME = "orders";
    private final List<Integer> lines = List.of(1, 2);
    static { System.out.println("loaded"); }

    /** Orders of the given size. */
    public Orders(int size) {
        super(size * 2);
        System.out.println("secret");
    }

    /** The sum of the lines. */
    public int total() {
        return lines.stream().mapToInt(Integer::intValue).sum();
    }

    public enum Kind { SMALL(1) { @Override int weight() { return 5; } }, LARGE(2);
        private final int size;
        Kind(int size) { this.size = size; }
        int weight() { return size; }
    }
}
'''


@pytest.mark.skipif(not shutil.which('java') or not shutil.which('javac'), reason='needs a JDK')
def test_java_sources_keep_their_declarations_and_still_compile(tmp_path):
    report = _stub(tmp_path, {
        'src/main/java/com/example/Orders.java': JAVA_SOURCE,
        'src/main/java/com/example/Base.java':
            'package com.example;\npublic class Base { public Base(int size) {} }\n'})
    stub = report['stubs']['src/main/java/com/example/Orders.java']
    assert '/** The sum of the lines. */' in stub and 'public int total() {' in stub
    assert 'super(size * 2);' in stub and 'SMALL(1)' in stub
    for code in ('secret', 'mapToInt', 'loaded', 'List.of'):
        assert code not in stub
    stubbed = tmp_path / 'stubbed'
    for name, text in report['stubs'].items():
        _write(stubbed, {name: text})
    subprocess.run(['javac', '-d', str(tmp_path / 'classes'),
                    *map(str, stubbed.rglob('*.java'))], check=True, capture_output=True)


TYPESCRIPT_SOURCE = '''import { session } from './session';

/** Where the API is. */
export const API_BASE_URL = import.meta.env.VITE_API ?? '/api';

/** Fetches JSON from the API. */
export async function getJson<T>(path: string): Promise<T> {
  const secret = await fetch(API_BASE_URL + path, { headers: session.headers });
  return secret.json();
}

export class OfflineError extends Error {
  constructor(message: string) {
    super(message);
    this.name = 'OfflineError';
  }
}

export const api = { get: (path: string) => fetch(path), base: '/api' };

initialize();
'''


@pytest.mark.skipif(not shutil.which('node') or not TYPESCRIPT.is_dir(),
                    reason='needs Node.js and the static check\'s TypeScript')
def test_typescript_sources_keep_their_declarations_and_lose_every_body(tmp_path):
    report = _stub(tmp_path, {'src/client.ts': TYPESCRIPT_SOURCE,
                              'src/env.d.ts': 'declare const x: number;\n'})
    stub = report['stubs']['src/client.ts']
    assert '/** Fetches JSON from the API. */' in stub
    assert 'export async function getJson<T>(path: string): Promise<T> {' in stub
    assert "constructor(message: string) { super(message); }" in stub
    assert "base: '/api'" in stub
    for code in ('secret', 'import.meta.env', 'initialize()', 'fetch(path)', "'OfflineError'"):
        assert code not in stub
    # Declarations already are what a stub would be.
    assert report['stubs']['src/env.d.ts'] == 'declare const x: number;\n'


def test_a_source_the_tool_cannot_read_is_skipped_not_copied(tmp_path):
    report = _stub(tmp_path, {'app/broken.py': 'def secret(:\n    return 1\n'})
    assert 'app/broken.py' not in report['stubs'] and 'app/broken.py' in report['skipped']
    assert any(item.startswith('app/broken.py') for item in report['errors'])
