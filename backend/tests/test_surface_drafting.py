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
