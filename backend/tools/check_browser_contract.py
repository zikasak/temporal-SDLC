"""Check each part's published page contract (contracts/parts/<part>/browser/) and run
the part's browser tests (<part>/browser-tests/), as the platform does before it routes a
change to a page: the contract's own checks, the conformance check against the built
client, and the browser tests in their trusted runner, every one in Docker without a
network. A client change that drops an element the contract declares, or that a browser
test relies on, fails here instead of in a later delivery's routing.

Run from anywhere with the backend's requirements installed and Docker available:
`python backend/tools/check_browser_contract.py`.
"""
import asyncio
import json
import shutil
import sys
import tempfile
import uuid
from pathlib import Path
from xml.etree import ElementTree

BACKEND = Path(__file__).resolve().parents[1]
ROOT = BACKEND.parent
sys.path.insert(0, str(BACKEND))

from app import docker_agents  # noqa: E402
from app.agent_workflows.host import build_image  # noqa: E402
from app.images import PLAYWRIGHT_IMAGE  # noqa: E402
from app.languages.typescript.browser import BROWSER_CONTRACT, BROWSER_SUITE  # noqa: E402
from app.routing.browser import (  # noqa: E402
    check_page_conformance, operations_list, read_document, read_page_contract)
from app.test_generation.components import runner_context  # noqa: E402

TESTS_DIR = 'browser-tests'


def untracked(suite: Path, viewports: dict) -> list[str]:
    """Tests the runner would leave out without failing: one without a viewport tag, or
    tagged only with viewports the page contract lacks, runs in no Playwright project."""
    errors = [f'{item} (not run)' for item in BROWSER_SUITE.untracked_tests(suite)]
    for case in sorted(BROWSER_SUITE.test_cases(suite)):
        viewport = BROWSER_SUITE.viewport_of(case)
        if viewport not in viewports:
            errors.append(f'{case}: tagged with viewport {viewport}, which viewports.json '
                          'does not have (not run)')
    return errors


async def run_tests(part: str, contract: Path, operations: list, work: Path) -> list[str]:
    """Run the part's browser tests in their trusted runner: the failures, by test, and
    every test the runner left out of its report."""
    suite = work / 'suite'
    shutil.copytree(ROOT / part / TESTS_DIR, suite,
                    ignore=shutil.ignore_patterns('node_modules', 'reports', 'test-results',
                                                  *BROWSER_SUITE.runner))
    viewports = json.loads((contract / 'viewports.json').read_text())
    errors = untracked(suite, viewports)
    expected = {case for case in BROWSER_SUITE.test_cases(suite)
                if BROWSER_SUITE.viewport_of(case) in viewports}
    context = work / 'context'
    runner_context(BROWSER_SUITE, ROOT, suite, context)
    shutil.copytree(contract, context / 'contract')
    (context / 'contract/operations.json').write_text(json.dumps(operations))
    image = await build_image(context, 'browser test runner', work / 'build.log',
                              build_args={**BROWSER_SUITE.build_args({'project': part}),
                                          'CLASSNAME_PREFIX': ''}, pull=False)
    name = f'browser-test-{uuid.uuid4().hex}'
    try:
        await docker_agents.docker(
            'create', '--name', name, '--network=none', '--cap-drop=ALL',
            '--security-opt=no-new-privileges', '--pids-limit=1024', '--memory=4g',
            '--shm-size=512m', image, timeout=60)
        await docker_agents.docker('start', name, timeout=60)
        status = int(await docker_agents.docker('wait', name, timeout=700))
        report = work / 'junit.xml'
        await docker_agents.docker('cp', f'{name}:/tests/reports/junit.xml', str(report),
                                   timeout=60)
    finally:
        await docker_agents.docker('rm', '-f', name, timeout=60)
        await docker_agents.docker('image', 'rm', '-f', image, timeout=60)
    failures, passed, reported = errors, 0, set()
    for case in ElementTree.parse(report).getroot().iter('testcase'):
        reported.add(BROWSER_SUITE.case_id(case.get('classname', ''), case.get('name', '')))
        if case.find('skipped') is not None:
            # test.skip or test.fixme, conditional or not: reported, but never run.
            failures.append(f'{case.get("classname")} > {case.get("name")}: skipped (not run)')
            continue
        failure = case.find('failure')
        if failure is None:
            failure = case.find('error')
        if failure is None:
            passed += 1
            continue
        message = (failure.get('message') or '').strip().splitlines()
        failures.append(f'{case.get("classname")} > {case.get("name")}: '
                        f'{message[0] if message else "failed"}')
    failures += [f'{case}: missing from the report (not run)'
                 for case in sorted(expected - reported)]
    print(f'{part}: {passed} browser tests passed, {len(failures)} failed or not run')
    if status != 0 and not failures:
        failures.append(f'the browser test runner exited with {status}')
    return failures


async def check_part(part: str, document: dict, work: Path) -> list[str]:
    contract = ROOT / 'contracts/parts' / part / 'browser'
    operations = operations_list(document)
    # Its own checks: fixtures against the API, operations, viewports.
    read_page_contract(contract, work / 'no-published', document)
    errors = []
    try:
        await check_page_conformance(BROWSER_CONTRACT, ROOT, part, contract, operations, [],
                                     work / 'conformance', work / 'logs')
        print(f'{part}: the page contract conforms to the built client')
    except RuntimeError as exc:
        errors.append(str(exc))
    if (ROOT / part / TESTS_DIR).is_dir():
        tests = work / 'tests'
        tests.mkdir()
        errors += await run_tests(part, contract, operations, tests)
    return errors


async def main() -> int:
    parts = sorted(path.parent.name for path in (ROOT / 'contracts/parts').glob('*/browser')
                   if (path / 'pages.json').is_file())
    if not parts:
        print('No published page contract')
        return 0
    document = read_document((ROOT / 'contracts/openapi.yaml').read_text())
    await docker_agents.ensure_image(PLAYWRIGHT_IMAGE)
    errors = []
    for part in parts:
        # Resolved: the copies skip any file below a symlink, such as macOS's /var.
        work = Path(tempfile.mkdtemp(prefix=f'browser-{part}-')).resolve()
        (work / 'conformance').mkdir()
        try:
            errors += [f'{part}: {error}' for error in await check_part(part, document, work)]
        finally:
            shutil.rmtree(work, ignore_errors=True)
    for error in errors:
        print(error, file=sys.stderr)
    return 1 if errors else 0


if __name__ == '__main__':
    sys.exit(asyncio.run(main()))
