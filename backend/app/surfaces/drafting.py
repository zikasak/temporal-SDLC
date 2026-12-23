"""The surface files an onboarding drafts: `.sdlc/surfaces.yaml`, each command surface's
runner Dockerfile, run script, AUTHORING.md and a smoke test, and the http surface's entry.

The LLM proposes surfaces; this module turns each proposal into files by a fixed layout,
validates them with the descriptor's own parser, and removes a surface that failed its
smoke test, so that what is published is exactly what ran. It does no I/O.
"""

import re
from dataclasses import dataclass, field
from typing import Any

import yaml

from app.surfaces.descriptor import DESCRIPTOR_PATH, NAME, Descriptor, DescriptorError, parse

MAX_PROPOSED = 5
MAX_FILE_CHARS = 60_000
MAX_TESTS = 20
# The contract test project every language's HTTP suite publishes, which the http surface
# names as its runner: the platform writes and runs it, so nothing of it is drafted.
HTTP_RUNNER = 'contract-tests/Dockerfile'
HTTP_RUN = 'contract-tests/run-tests.sh'
HTTP_TESTS_DIR = 'contract-tests'
KINDS = ('http', 'command')
_USER = re.compile(r'(?mi)^\s*USER\s+(\S+)')
_START = re.compile(r'(?mi)^\s*(CMD|ENTRYPOINT)\b')


@dataclass
class Proposal:
    """One surface the LLM detected, with the files of a command surface's runner."""
    name: str
    kind: str
    description: str
    dockerfile: str = ''
    run_script: str = ''
    authoring: str = ''
    # The smoke test: files under the surface's tests directory, by path within it.
    tests: dict[str, str] = field(default_factory=dict)
    test_glob: str = ''


def runner_dir(name: str) -> str:
    return f'.sdlc/runners/{name}'


def tests_dir(name: str) -> str:
    return f'tests/{name}'


def test_path(name: str, path: str) -> str:
    """A smoke test's path within the surface's tests directory. The LLM gives it either
    there or from the repository root, as `tests/<name>/smoke.rs`, which would otherwise
    land in `tests/<name>/tests/<name>/`, where the run script does not look."""
    return path.removeprefix(f'{tests_dir(name)}/')


def check(proposal: Proposal) -> None:
    """Raise ValueError, saying why in words the LLM can act on, for an unusable proposal."""
    if not NAME.fullmatch(proposal.name):
        raise ValueError('The name must be 1 to 40 lowercase letters, digits, _ and -.')
    if proposal.kind not in KINDS:
        raise ValueError('kind must be http or command.')
    if not proposal.description.strip() or len(proposal.description) > 500:
        raise ValueError('The description must be one or two sentences.')
    if proposal.kind == 'http':
        return
    for what, text in (('dockerfile', proposal.dockerfile), ('run_script', proposal.run_script),
                       ('authoring', proposal.authoring)):
        if not text.strip() or len(text) > MAX_FILE_CHARS:
            raise ValueError(f'{what} is required and at most {MAX_FILE_CHARS} characters.')
    user = _USER.findall(proposal.dockerfile)
    if not user or user[-1].split(':')[0] in ('root', '0'):
        raise ValueError('The runner Dockerfile must end as a non-root USER: the sandbox '
                         'refuses a runner image that runs as root.')
    if not _START.search(proposal.dockerfile):
        raise ValueError('The runner Dockerfile needs a CMD or ENTRYPOINT that runs the '
                         'run script, which writes JUnit XML to $REPORT_DIR (/reports).')
    run_script = f'{runner_dir(proposal.name)}/run-tests.sh'
    if run_script not in proposal.dockerfile:
        raise ValueError(f'The runner Dockerfile must copy {run_script} and run it. It is '
                         'built with the repository root as its context, so every COPY '
                         'source is a path from the repository root.')
    if not proposal.tests or len(proposal.tests) > MAX_TESTS:
        raise ValueError(f'Give a smoke test: 1 to {MAX_TESTS} test files.')
    for path, text in proposal.tests.items():
        parts = path.split('/')
        if (not path or path.startswith('/') or '..' in parts or '\\' in path or ':' in path
                or any(not part for part in parts) or len(path) > 200
                or len(text) > MAX_FILE_CHARS):
            raise ValueError(f'The test path {path[:80]!r} must be a relative path inside the '
                             'surface\'s tests directory.')
    paths = [test_path(proposal.name, path) for path in proposal.tests]
    if len(set(paths)) != len(paths):
        raise ValueError(f'Give each test file its own path within {tests_dir(proposal.name)}/.')
    # Cargo compiles tests/<name>/main.rs as the `<name>` integration-test target and
    # nothing else in that directory, so a runner that runs `cargo test --test <name>`
    # needs the smoke test at main.rs: under any other name it is never built, and the
    # surface would fail its smoke test in the sandbox.
    if re.search(rf'--test[=\s]+{re.escape(proposal.name)}(?![\w-])',
                 f'{proposal.dockerfile}\n{proposal.run_script}'):
        if 'main.rs' not in {test_path(proposal.name, path) for path in proposal.tests}:
            raise ValueError(
                f'The runner runs `cargo test --test {proposal.name}`, but Cargo builds '
                f'only `{tests_dir(proposal.name)}/main.rs` as that target. Name the smoke '
                f'test `main.rs`, or run the test files another way.')


def _entry(proposal: Proposal, http_glob: str) -> dict[str, Any]:
    if proposal.kind == 'http':
        return {'kind': 'http', 'description': proposal.description.strip(),
                'runner': HTTP_RUNNER, 'run': HTTP_RUN, 'tests_dir': HTTP_TESTS_DIR,
                'test_glob': http_glob}
    base = tests_dir(proposal.name)
    return {'kind': 'command', 'description': proposal.description.strip(),
            'runner': f'{runner_dir(proposal.name)}/Dockerfile',
            'run': f'{runner_dir(proposal.name)}/run-tests.sh',
            'tests_dir': base,
            'test_glob': proposal.test_glob.strip() or f'{base}/**/*',
            'authoring': f'{runner_dir(proposal.name)}/AUTHORING.md'}


def build_files(proposals: list[Proposal], http_glob: str = f'{HTTP_TESTS_DIR}/**/*'
                ) -> dict[str, str]:
    """The files of the proposals by repository path, with the descriptor. Raises
    ValueError for a proposal that is unusable or a descriptor that does not read back as
    the proposals say."""
    if not proposals or len(proposals) > MAX_PROPOSED:
        raise ValueError(f'Propose 1 to {MAX_PROPOSED} surfaces.')
    names = [item.name for item in proposals]
    if len(set(names)) != len(names):
        raise ValueError('Each surface needs its own name.')
    if sum(item.kind == 'http' for item in proposals) > 1:
        raise ValueError('A project has at most one http surface.')
    files: dict[str, str] = {}
    entries: dict[str, Any] = {}
    for proposal in proposals:
        check(proposal)
        entries[proposal.name] = _entry(proposal, http_glob)
        if proposal.kind == 'command':
            directory = runner_dir(proposal.name)
            files[f'{directory}/Dockerfile'] = proposal.dockerfile.rstrip() + '\n'
            files[f'{directory}/run-tests.sh'] = proposal.run_script.rstrip() + '\n'
            files[f'{directory}/AUTHORING.md'] = proposal.authoring.rstrip() + '\n'
            for path, text in proposal.tests.items():
                files[f'{tests_dir(proposal.name)}/{test_path(proposal.name, path)}'] = (
                    text.rstrip() + '\n')
    files[DESCRIPTOR_PATH] = yaml.safe_dump({'surfaces': entries}, sort_keys=False,
                                            default_flow_style=False)
    read = parse(files[DESCRIPTOR_PATH])
    if read.problems or {item.name for item in read.surfaces} != set(names):
        raise ValueError('The descriptor is invalid: '
                         + '; '.join(f'{name}: {why}' for name, why in read.problems.items()))
    return files


def descriptor_of(files: dict[str, str]) -> Descriptor:
    try:
        return parse(files.get(DESCRIPTOR_PATH, ''))
    except DescriptorError:
        return Descriptor()


def without(files: dict[str, str], excluded: set[str]) -> dict[str, str]:
    """The files with every excluded surface removed: its entry of the descriptor, its
    runner, run script, AUTHORING.md and smoke test. Without a surface left, no descriptor
    is published at all."""
    if not excluded:
        return dict(files)
    kept = {path: text for path, text in files.items() if path != DESCRIPTOR_PATH and not any(
        path.startswith((f'{runner_dir(name)}/', f'{tests_dir(name)}/')) for name in excluded)}
    try:
        data = yaml.safe_load(files.get(DESCRIPTOR_PATH, '')) or {}
    except yaml.YAMLError:
        data = {}
    entries = {name: entry for name, entry in (data.get('surfaces') or {}).items()
               if name not in excluded}
    if entries:
        kept[DESCRIPTOR_PATH] = yaml.safe_dump({'surfaces': entries}, sort_keys=False,
                                               default_flow_style=False)
    return kept
