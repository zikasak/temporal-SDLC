"""The surface files an onboarding drafts: a command surface's runner is built with the
repository root as its context, and the http surface's test glob names the files of the
contract suite where they are in the repository."""
from pathlib import Path

import pytest

from app.onboarding.activities import _http_glob
from app.surfaces import authored, drafting

RUN = '#!/usr/bin/env bash\ncargo test --offline\n'


def _command(dockerfile: str) -> drafting.Proposal:
    return drafting.Proposal(
        name='rust-modules', kind='command', description='The crate tested in-process.',
        dockerfile=dockerfile, run_script=RUN, authoring='Write #[test] functions.',
        tests={'smoke.rs': '#[test]\nfn works() {}\n'})


@pytest.mark.parametrize('source, accepted', [
    # The context is the repository root, where no run-tests.sh is: the build would fail.
    ('run-tests.sh', False),
    ('.sdlc/runners/rust-modules/run-tests.sh', True),
])
def test_a_runner_copies_its_run_script_from_the_repository_root(source, accepted):
    proposal = _command(
        'FROM rust:1-bookworm\nCOPY . /app\n'
        f'COPY {source} /usr/local/bin/run-tests.sh\n'
        'USER tester\nCMD ["/usr/local/bin/run-tests.sh"]\n')
    if accepted:
        drafting.check(proposal)
    else:
        with pytest.raises(ValueError, match='repository root'):
            drafting.check(proposal)


RUNNER = ('FROM rust:1-bookworm\nCOPY . /app\n'
          'COPY .sdlc/runners/rust-modules/run-tests.sh /usr/local/bin/run-tests.sh\n'
          'USER tester\nCMD ["/usr/local/bin/run-tests.sh"]\n')


@pytest.mark.parametrize('given', ['smoke.rs', 'tests/rust-modules/smoke.rs'])
def test_a_smoke_test_lands_directly_in_its_tests_directory(given):
    # Given from the repository root, it once landed in tests/rust-modules/tests/rust-modules/,
    # where the run script found no tests and the surface was excluded.
    proposal = _command(RUNNER)
    proposal.tests = {given: '#[test]\nfn works() {}\n'}
    files = drafting.build_files([proposal])
    assert [path for path in files if path.startswith('tests/')] == [
        'tests/rust-modules/smoke.rs']


def test_two_smoke_tests_at_the_same_path_are_refused():
    proposal = _command(RUNNER)
    proposal.tests = {'smoke.rs': '', 'tests/rust-modules/smoke.rs': ''}
    with pytest.raises(ValueError, match='its own path'):
        drafting.check(proposal)


RUNS_SURFACE_TARGET = '#!/usr/bin/env bash\ncargo test --offline --test rust-modules\n'
RUNS_OTHER_TARGET = '#!/usr/bin/env bash\ncargo test --offline --test other\n'


def test_a_cargo_test_target_requires_its_main_rs():
    # cargo test --test <name> only resolves tests/<name>/main.rs, so a smoke test named
    # anything else is never compiled and the surface fails its smoke test in the sandbox.
    proposal = _command(RUNNER)
    proposal.run_script = RUNS_SURFACE_TARGET
    proposal.tests = {'smoke.rs': '#[test]\nfn works() {}\n'}
    with pytest.raises(ValueError, match='main.rs'):
        drafting.check(proposal)


def test_a_cargo_test_target_with_main_rs_is_accepted():
    proposal = _command(RUNNER)
    proposal.run_script = RUNS_SURFACE_TARGET
    proposal.tests = {'main.rs': '#[test]\nfn works() {}\n'}
    drafting.check(proposal)


def test_a_cargo_target_other_than_the_surface_is_not_policed():
    # --test <other> names a target outside the surface's tests directory, such as the
    # project's own tests; the surface's smoke test files are not that target.
    proposal = _command(RUNNER)
    proposal.run_script = RUNS_OTHER_TARGET
    proposal.tests = {'smoke.rs': '#[test]\nfn works() {}\n'}
    drafting.check(proposal)


@pytest.mark.parametrize('language, test_file', [
    ('rust', 'contract-tests/tests/orders.rs'),
    ('python', 'contract-tests/tests/test_orders.py'),
    (None, 'contract-tests/tests/anything.txt'),
])
def test_the_http_surface_globs_its_contract_tests_in_the_repository(language, test_file):
    files = drafting.build_files(
        [drafting.Proposal(name='api', kind='http', description='The HTTP API.')],
        _http_glob(language))
    surface = drafting.descriptor_of(files).get('api')
    assert surface is not None
    assert authored.is_test_file(surface, Path(test_file))
