"""The fixture repositories the evals work on, the cases built from them, and the run of a
fixture's contract tests against its service that gives a diagnosis case its failure.

A case never ships the artefacts a stage reads: they are built from the fixture each time,
so the labels stay true to the fixture. A diagnosis case changes the fixture by its
`mutations` (exact text replacements and appended text), and its contract tests are then
run against its service, here, without Docker: the run's JUnit report and logs are what
the diagnosis reads, as verification would have left them.

Nothing an agent is given may say it is an eval, or which case: the paths of a run are
rewritten to those of the verification's containers, and `check_unmarked` refuses a
workspace that still names the case or this directory."""
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any, cast

from app.api_design.openapi import render_openapi
from app.github.checkout import CHECKOUT_DIR, CONTRACTS_DIR, TESTS_DIR
from app.languages.python import PYTHON
from app.requirements.document import render_requirements_markdown
from app.verification.activities import summarize_reports
from app.verification.models import VERIFICATION_RUNS_DIR

EVALS = Path(__file__).resolve().parent
FIXTURES = EVALS / 'fixtures'
CASES = EVALS / 'cases'
SERVICE_START_SECONDS = 30
SUITE_SECONDS = 300


class FixtureError(RuntimeError):
    """A case that does not fit its fixture: its label could not be trusted."""


def load_cases(stage: str) -> tuple[str, list[dict[str, Any]]]:
    data = json.loads((CASES / f'{stage}.json').read_text())
    ids = [case['id'] for case in data['cases']]
    if len(ids) != len(set(ids)):
        raise FixtureError(f'{stage} cases repeat an id')
    return data['fixture'], data['cases']


def contract(repository: Path) -> dict[str, Any]:
    """What the delivery's context says of the contract the repository publishes."""
    root = repository / CONTRACTS_DIR
    requirements = json.loads((root / 'requirements.json').read_text())
    return {'requirements': requirements,
            'requirements_document': render_requirements_markdown(requirements),
            'api_design': json.loads((root / 'api.json').read_text()),
            'language': PYTHON.name}


def brief(repository: Path, requirements: list[dict[str, Any]],
          retired: Sequence[str] = ()) -> dict[str, Any]:
    """A change's brief: its requirements, and the published requirements it ends."""
    published = {item['id']: item for item in contract(repository)['requirements']}
    ended = [published[requirement] for requirement in retired]
    return {'requirements': requirements,
            'requirements_document': render_requirements_markdown(
                cast(Any, requirements), retired=ended),
            'retired': ended}


def checkout(fixture: str, target: Path, mutations: Sequence[dict[str, str]] = ()) -> None:
    """The fixture as a repository holds it, with its OpenAPI document rendered from its
    API design and the case's mutations applied. A mutation replaces `find` by `replace`,
    or adds `append` to the end of its file. One whose text is not in its file exactly
    once is refused, since the case would then no longer say what it labels."""
    shutil.copytree(FIXTURES / fixture, target,
                    ignore=shutil.ignore_patterns('__pycache__', '.pytest_cache'))
    for mutation in mutations:
        file = target / mutation['file']
        text = file.read_text()
        if 'append' in mutation:
            file.write_text(text + mutation['append'])
            continue
        if text.count(mutation['find']) != 1:
            raise FixtureError(f'{mutation["file"]}: the text to replace is not there exactly '
                               f'once: {mutation["find"][:80]!r}')
        file.write_text(text.replace(mutation['find'], mutation['replace']))
    api = json.loads((target / CONTRACTS_DIR / 'api.json').read_text())
    (target / CONTRACTS_DIR / 'openapi.yaml').write_text(render_openapi(api))
    (target / CONTRACTS_DIR / 'language.json').write_text(json.dumps({'name': PYTHON.name}))


def _as_in_containers(run_dir: Path, repository: Path) -> None:
    """Rewrite this host's paths in a run's artefacts to those of the containers a
    verification runs in: they name the session and this checkout, which an agent in
    production never sees."""
    places = {repository / TESTS_DIR: '/tests', repository: '/service',
              run_dir / 'reports': '/tests/reports', run_dir: '/tests',
              Path(sys.prefix): '/usr/local', Path(sys.base_prefix): '/usr/local'}
    names = {str(spelling): name for path, name in places.items()
             for spelling in (path.resolve(), path)}
    for file in (run_dir / 'service_log.log', run_dir / 'runner_log.log',
                 run_dir / 'reports' / 'junit.xml'):
        text = file.read_text()
        # The longest first: one place is inside another.
        for path in sorted(names, key=len, reverse=True):
            text = text.replace(path, names[path])
        file.write_text(text)


def check_unmarked(workspace: Path, case: str, session_dir: Path) -> None:
    """Nothing in an agent's prepared workspace names the case, whose id tells its label,
    or a place of this host: the session's directory, the evals or their Python."""
    places = {str(spelling) for path in (session_dir, EVALS.parent, Path(sys.prefix))
              for spelling in (path, path.resolve())}
    marks = re.compile('|'.join([r'\bevals\b|\beval-', *map(re.escape, (case, *places))]),
                       re.IGNORECASE)
    for file in sorted(workspace.rglob('*')):
        if not file.is_file():
            continue
        relative = file.relative_to(workspace)
        found = marks.search(str(relative)) or marks.search(
            file.read_text(encoding='utf-8', errors='replace'))
        if found:
            raise FixtureError(f'Case {case}: the agent would read {found.group()!r} in '
                               f'{relative}')


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


def _wait_for(port: int, service: subprocess.Popen) -> None:
    deadline = time.monotonic() + SERVICE_START_SECONDS
    while time.monotonic() < deadline:
        if service.poll() is not None:
            return
        try:
            with socket.create_connection(('127.0.0.1', port), timeout=1):
                return
        except OSError:
            time.sleep(0.1)
    raise FixtureError('The fixture service did not start')


def run_suite(repository: Path, run_dir: Path) -> tuple[dict[str, Any], int | None]:
    """Run the repository's contract tests against its service, leaving in `run_dir` what
    a verification run leaves: reports/junit.xml, service_log.log and runner_log.log.
    Returns the summary of the reports and pytest's exit status."""
    (run_dir / 'reports').mkdir(parents=True)
    port = _free_port()
    environment = {**os.environ, 'PYTHONPATH': str(repository / 'src'),
                   'PYTHONDONTWRITEBYTECODE': '1'}
    with (run_dir / 'service_log.log').open('w') as service_log:
        service = subprocess.Popen(
            [sys.executable, '-m', 'uvicorn', 'rooms.main:app', '--host', '127.0.0.1',
             '--port', str(port)], cwd=repository, env=environment, stdout=service_log,
            stderr=subprocess.STDOUT)
        try:
            _wait_for(port, service)
            runner = subprocess.run(
                [sys.executable, '-m', 'pytest', '-p', 'no:cacheprovider',
                 f'--junitxml={run_dir / "reports" / "junit.xml"}'],
                check=False, cwd=repository / TESTS_DIR, capture_output=True, text=True,
                timeout=SUITE_SECONDS,
                env={**os.environ, 'SERVICE_BASE_URL': f'http://127.0.0.1:{port}',
                     'PYTEST_DISABLE_PLUGIN_AUTOLOAD': '1', 'PYTHONDONTWRITEBYTECODE': '1'})
        finally:
            service.terminate()
            try:
                service.wait(timeout=10)
            except subprocess.TimeoutExpired:
                service.kill()
    (run_dir / 'runner_log.log').write_text(runner.stdout + runner.stderr)
    _as_in_containers(run_dir, repository)
    summary = summarize_reports(run_dir / 'reports', PYTHON.test_reports)
    return summary, runner.returncode


def failed_run(session_id: str, session_dir: Path, repository: Path) -> dict[str, Any]:
    """Verify the repository as a delivery's verification would: its result, with the
    run's artefacts under the session's verification runs."""
    token = uuid.uuid4().hex
    run_dir = session_dir / VERIFICATION_RUNS_DIR / token
    started = time.monotonic()
    summary, exit_code = run_suite(repository, run_dir)
    return {'session_id': session_id,
            'status': 'failed' if summary['failures'] or summary['errors'] else 'passed',
            **summary, 'duration_seconds': round(time.monotonic() - started, 2),
            'exit_code': exit_code,
            'service_log': (run_dir / 'service_log.log').read_text()[-20000:],
            'runner_log': (run_dir / 'runner_log.log').read_text()[-20000:],
            'error': None, 'path': str(run_dir)}


def failing_names(verification: dict[str, Any]) -> set[str]:
    return {item['name'] for item in verification.get('test_failures') or []}


def lines_of(repository: Path, place: dict[str, str]) -> dict[str, Any]:
    """A place a label names in the repository's code by its text, as the lines from
    `start` to `end` of its `file`: line numbers alone would silently go stale."""
    text = (repository / place['file']).read_text()
    for anchor in (place['start'], place['end']):
        if text.count(anchor) != 1:
            raise FixtureError(f'{place["file"]}: {anchor!r} is not there exactly once')
    first, last = (text[:text.index(place[key])].count('\n') + 1 for key in ('start', 'end'))
    if last < first:
        raise FixtureError(f'{place["file"]}: {place["end"]!r} comes before {place["start"]!r}')
    return {'file': place['file'], 'first': first, 'last': last}


def check_fixture(fixture: str) -> None:
    """The unchanged fixture passes all of its contract tests: a case's failures are then
    its mutations' alone."""
    with tempfile.TemporaryDirectory() as temporary:
        repository = Path(temporary) / CHECKOUT_DIR
        checkout(fixture, repository)
        summary, _ = run_suite(repository, Path(temporary) / 'run')
    if summary['failures'] or summary['errors']:
        raise FixtureError(f'Fixture {fixture} fails its own contract tests: '
                           f'{sorted(item["name"] for item in summary["test_failures"])}')
