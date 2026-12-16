"""The Python conformance runner: the alias check and stubtest both report, and the check
fails when either does. stubtest is handed the modules stubtest_modules.py names: it
compiles a package's submodules itself, and mypy refuses the build when one is compiled
twice ("Duplicate module named"), as it is when a submodule is named beside its package."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

CHECK = Path(__file__).parents[1] / 'app/languages/python/component_contract/check.sh'
STUBTEST_MODULES = (Path(__file__).parents[1]
                    / 'app/languages/python/component_contract/stubtest_modules.py')
# Stands in for all three steps: prints what it was run as and exits as the test asks.
FAKE_PYTHON = '''#!/usr/bin/env bash
if [ "$1" = /literals.py ]; then
    echo "literals ${*:3}"
    exit "$LITERALS_EXIT"
fi
if [ "$1" = /stubtest_modules.py ]; then
    # Stands in for the tool: names every module but the last, as it does for a submodule
    # whose package it names beside it.
    printf '%s\\n' "${@:2}" | sed '$d'
    exit "${MODULES_EXIT:-0}"
fi
echo "stubtest ${@: -1}"
exit "$STUBTEST_EXIT"
'''


@pytest.mark.parametrize('literals, stubtest, status', [
    (0, 0, 0), (1, 0, 1), (0, 1, 1), (1, 1, 1),
])
def test_both_steps_run_and_either_fails_the_check(tmp_path, literals, stubtest, status):
    fake = tmp_path / 'python'
    fake.write_text(FAKE_PYTHON)
    fake.chmod(0o755)
    result = subprocess.run(
        ['bash', str(CHECK), 'app.delivery.models', 'app.delivery.service'],
        capture_output=True, text=True,
        env={**os.environ, 'PATH': f'{tmp_path}:{os.environ["PATH"]}',
             'LITERALS_EXIT': str(literals), 'STUBTEST_EXIT': str(stubtest)})
    # stubtest runs even when the alias check failed, so neither hides the other; it is
    # handed the modules the tool names, not every stubbed one.
    assert result.stdout.splitlines() == ['literals app.delivery.models app.delivery.service',
                                          'stubtest app.delivery.models']
    assert result.returncode == status


def test_the_check_fails_when_the_tool_cannot_name_the_modules(tmp_path):
    fake = tmp_path / 'python'
    fake.write_text(FAKE_PYTHON)
    fake.chmod(0o755)
    result = subprocess.run(
        ['bash', str(CHECK), 'app.delivery.models', 'app.delivery.service'],
        capture_output=True, text=True,
        env={**os.environ, 'PATH': f'{tmp_path}:{os.environ["PATH"]}',
             'LITERALS_EXIT': '0', 'STUBTEST_EXIT': '0', 'MODULES_EXIT': '1'})
    assert result.returncode == 1
    assert 'could not name the modules' in result.stderr
    # stubtest does not run over a list the tool did not name.
    assert result.stdout.splitlines() == ['literals app.delivery.models app.delivery.service']


def _named(root: Path, *modules: str) -> list[str]:
    result = subprocess.run([sys.executable, str(STUBTEST_MODULES), *modules], cwd=root,
                            capture_output=True, text=True,
                            env={**os.environ, 'MYPYPATH': str(root / 'components')})
    assert result.returncode == 0, result.stderr
    return result.stdout.split()


def test_a_submodule_is_named_only_through_its_package(tmp_path):
    """A contract stubs a package and a submodule beside it — a collaborator's stub beside
    a seam's: stubtest compiles the package's submodules itself, so naming the submodule
    beside its package would have mypy refuse the build as a duplicate module, which
    failed a conformance check that way. The tool leaves the submodule out, and stubtest
    still checks its stub through the package."""
    components = tmp_path / 'components'
    (components / 'app/languages/rust/deep').mkdir(parents=True)
    for path in ('app/languages/__init__.pyi', 'app/languages/rust/__init__.pyi',
                 'app/languages/rust/deep/__init__.pyi', 'app/store.pyi'):
        (components / path).write_text('X: int\n')
    assert _named(tmp_path, 'app.store', 'app.languages', 'app.languages.rust',
                  'app.languages.rust', 'app.languages.rust.deep') == [
        'app.store', 'app.languages']


def test_a_module_beside_a_plain_module_stub_stays(tmp_path):
    """A module stub (a `.pyi` file, not a package's `__init__.pyi`) compiles no
    submodules: a module beside one is named as it is, or its stub would go unchecked."""
    components = tmp_path / 'components'
    (components / 'app/languages/rust').mkdir(parents=True)
    (components / 'app/languages.pyi').write_text('def go() -> None: ...\n')
    (components / 'app/languages/rust/__init__.pyi').write_text('X: int\n')
    assert _named(tmp_path, 'app.languages', 'app.languages.rust') == [
        'app.languages', 'app.languages.rust']
