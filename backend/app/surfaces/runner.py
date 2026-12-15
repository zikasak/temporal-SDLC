"""Running a surface's runner in the sandbox, and reading the JUnit XML it writes.

The runner is the repository's own: its Dockerfile is built with the repository tree as
the build context, and the image runs its run script as its command. The platform sets
`REPORT_DIR` (where the run script writes JUnit XML, FR-331) and, for an http surface, the
service's address (`SERVICE_BASE_URL`, TR-31). The container is confined as every
verification container is (NFR-25): no capability, no new privilege, bounded processes,
memory and CPUs, a non-root user, and no network but the http surface's own.
"""

import asyncio
import json
import logging
import re
import shutil
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app import docker_agents
from app.asyncio_utils import run_sync
from app.surfaces import junit
from app.surfaces.results import MAX_FAILURE_DETAILS
from app.surfaces.descriptor import Surface
from app.surfaces.registry import get_kind

logger = logging.getLogger(__name__)

# Where the run script writes its reports in the runner container.
REPORT_DIR = '/reports'
SERVICE_ALIAS = 'service'
SERVICE_PORT = 8080
RUN_SECONDS = 750
BUILD_SECONDS = 1500
LOG_LIMIT = 8000
CONSTRAINTS = ('--cap-drop=ALL', '--security-opt=no-new-privileges', '--pids-limit=256',
               '--memory=4g', '--cpus=2')
DOCKERFILE = re.compile(r'(?:.*/)?(?:Dockerfile(?:\..*)?|.*\.Dockerfile)')
# Exit codes of a run that was stopped rather than one that finished.
STOPPED_EXIT_CODES = {124, 125, 137, 143}


class RunnerError(RuntimeError):
    """Why a surface's runner could not be built or run: told to the user."""


@dataclass
class SurfaceRun:
    """The outcome of one surface's run: `passed`, `failed` (tests failed) or `error`
    (nothing to judge)."""
    surface: str
    kind: str
    status: str = 'error'
    exit_code: int | None = None
    cases: list[junit.Case] = field(default_factory=list)
    log: str = ''
    error: str | None = None
    duration_seconds: float = 0.0

    def counts(self) -> dict[str, int]:
        return junit.summary(self.cases)

    def record(self) -> dict[str, Any]:
        counts = self.counts()
        failures = [{'class_name': case.class_name[:256], 'name': case.name[:256],
                     'kind': 'error' if case.outcome == 'error' else 'failure',
                     'message': case.message[:2000], 'identity': case.identity}
                    for case in self.cases if case.outcome in ('failed', 'error')]
        return {'surface': self.surface, 'kind': self.kind, 'status': self.status,
                'exit_code': self.exit_code, **counts,
                'test_failures': failures[:MAX_FAILURE_DETAILS],
                'details_truncated': len(failures) > MAX_FAILURE_DETAILS,
                'identities': [case.identity for case in self.cases][:1000],
                # Each test's file and outcome, which tell the new tests' results apart.
                'cases': [{'identity': case.identity, 'file': case.file,
                           'outcome': case.outcome} for case in self.cases][:1000],
                'log': self.log, 'error': self.error,
                'duration_seconds': round(self.duration_seconds, 3)}


def is_dockerfile(path: str) -> bool:
    return bool(DOCKERFILE.fullmatch(path))


async def _build(tree: Path, surface: Surface, work: Path) -> str:
    """The surface's runner image, built from its Dockerfile with the tree as context."""
    dockerfile = tree / surface.runner
    if dockerfile.is_symlink() or not dockerfile.is_file():
        raise RunnerError(f'The runner file {surface.runner} of surface {surface.name} does '
                          'not exist.')
    if not is_dockerfile(surface.runner):
        raise RunnerError(f'The runner {surface.runner} of surface {surface.name} is a build '
                          'script: this worker builds runners from a Dockerfile only.')
    iid = work / f'image-{uuid.uuid4().hex}'
    try:
        await docker_agents.docker(
            'build', '-f', str(dockerfile), '--iidfile', str(iid), str(tree),
            timeout=BUILD_SECONDS, log_path=work / f'build-{surface.name}.log')
    except Exception as exc:
        raise RunnerError(f'The runner of surface {surface.name} could not be built: '
                          f'{str(exc)[-1500:]}') from exc
    image = (await run_sync(iid.read_text)).strip()
    if not re.fullmatch(r'sha256:[0-9a-f]{64}', image):
        raise RunnerError(f'Docker returned an invalid image ID for surface {surface.name}.')
    return image


async def _check_user(image: str) -> None:
    user = await docker_agents.docker('image', 'inspect', '--format', '{{.Config.User}}',
                                      image, timeout=30)
    account = user.split(':', 1)[0]
    if not account or account == 'root' or (account.isdigit() and int(account) == 0):
        raise RunnerError('A runner image must declare a non-root runtime user.')


async def run_surface(session_id: str, tree: Path, surface: Surface, work: Path, *,
                      service_image: str | None = None) -> SurfaceRun:
    """Build the surface's runner, run it and read the JUnit reports it wrote to
    $REPORT_DIR. Never raises for the runner's own failure: the run says why."""
    import time

    from app.verification.activities import collect_reports
    from app.languages import TestReports

    run = SurfaceRun(surface=surface.name, kind=surface.kind)
    started = time.monotonic()
    token = uuid.uuid4().hex
    names = {'runner': f'surface-{token}-runner', 'service': f'surface-{token}-service',
             'network': f'surface-{token}'}
    created: set[str] = set()
    network_created = False
    built: list[str] = []
    needs_service = get_kind(surface.kind).needs_service
    await run_sync(work.mkdir, parents=True, exist_ok=True)
    try:
        try:
            image = await _build(tree, surface, work)
            built.append(image)
            await _check_user(image)
            options: list[str] = []
            if needs_service:
                if not service_image:
                    raise RunnerError(f'Surface {surface.name} is an http surface, which '
                                      'needs the built service to run against.')
                await _check_user(service_image)
                await docker_agents.docker(
                    'network', 'create', '--label', f'temporal.verification={session_id}',
                    names['network'], timeout=30)
                network_created = True
                await docker_agents.docker(
                    'create', '--name', names['service'], '--pull=never', '--network',
                    names['network'], '--network-alias', SERVICE_ALIAS, '--label',
                    f'temporal.verification={session_id}', *CONSTRAINTS, service_image,
                    timeout=30)
                created.add(names['service'])
                options = ['--network', names['network'], '-e',
                           f'SERVICE_BASE_URL=http://{SERVICE_ALIAS}:{SERVICE_PORT}',
                           '-e', f'SERVICE_WAIT_HOST={SERVICE_ALIAS}', '-e',
                           f'SERVICE_WAIT_PORT={SERVICE_PORT}']
                await docker_agents.docker('start', names['service'], timeout=30)
            else:
                options = ['--network=none']
            await docker_agents.docker(
                'create', '--name', names['runner'], '--pull=never', '--label',
                f'temporal.verification={session_id}', *CONSTRAINTS, *options,
                '-e', f'REPORT_DIR={REPORT_DIR}', image, timeout=30)
            created.add(names['runner'])
            await docker_agents.docker('start', names['runner'], timeout=30)
            async with docker_agents.forward_logs(
                    names['runner'], f'surface {surface.name} {session_id}'):
                await docker_agents.docker('wait', names['runner'], timeout=RUN_SECONDS)
        except RunnerError as exc:
            run.error = str(exc)
        except Exception as exc:  # noqa: BLE001 - the run says why it did not finish
            run.error = f'Surface {surface.name} did not finish: {str(exc)[-1500:]}'
            logger.error('Surface run failed (session=%s, surface=%s): %s', session_id,
                         surface.name, run.error)
        if names['runner'] in created:
            try:
                run.log = (await docker_agents.docker(
                    'logs', '--tail', '200', names['runner'], timeout=30))[-LOG_LIMIT:]
            except Exception as exc:  # noqa: BLE001
                run.log = f'Could not retrieve logs: {str(exc)[-1000:]}'
            try:
                state = json.loads(await docker_agents.docker(
                    'inspect', '--format', '{{json .State}}', names['runner'], timeout=30))
                run.exit_code = state['ExitCode']
                if state.get('OOMKilled'):
                    run.error = run.error or f'Surface {surface.name} was OOM killed.'
            except Exception as exc:  # noqa: BLE001
                run.error = run.error or f'Could not inspect the runner: {str(exc)[-500:]}'
            reports = work / f'reports-{surface.name}'
            try:
                await collect_reports(names['runner'], reports,
                                      TestReports(REPORT_DIR, '*.xml'))
                run.cases = await run_sync(junit.parse_directory, reports, tree)
            except (RuntimeError, junit.ReportError) as exc:
                run.error = run.error or f'Surface {surface.name} left no usable JUnit XML: {exc}'
        if run.error is None and run.exit_code in STOPPED_EXIT_CODES:
            run.error = f'The runner of surface {surface.name} timed out or was terminated.'
        if run.error is None:
            failed = any(case.outcome in ('failed', 'error') for case in run.cases)
            if run.exit_code == 0 and not failed:
                run.status = 'passed'
            elif failed and run.exit_code not in (0, None):
                run.status = 'failed'
            else:
                run.error = (f'The exit status of the runner of surface {surface.name} does '
                             'not match its JUnit reports.')
    finally:
        task = asyncio.create_task(_cleanup(names, created, network_created, built))
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            await task
            raise
    run.duration_seconds = time.monotonic() - started
    return run


async def _cleanup(names: dict[str, str], created: set[str], network: bool,
                   images: list[str] | None = None) -> None:
    for name in sorted(created, reverse=True):
        try:
            await docker_agents.docker('rm', '-f', name, timeout=30)
        except Exception:  # noqa: BLE001
            logger.warning('Could not remove surface container %s', name)
    if network:
        try:
            await docker_agents.docker('network', 'rm', names['network'], timeout=30)
        except Exception:  # noqa: BLE001
            logger.warning('Could not remove surface network %s', names['network'])
    # The runner image is built for this run alone: leaving it would fill the worker's disk.
    for image in images or []:
        try:
            await docker_agents.docker('image', 'rm', '-f', image, timeout=60)
        except Exception:  # noqa: BLE001
            logger.warning('Could not remove surface runner image %s', image)


def combine(runs: list[SurfaceRun]) -> dict[str, Any]:
    """The runs as one VerificationResult-shaped record, which the delivery judges like the
    contract tests' run: `passed` only when every surface passed; any error is an error."""
    total = {'tests': 0, 'passed': 0, 'failures': 0, 'errors': 0, 'skipped': 0}
    failures: list[dict[str, Any]] = []
    errors = [run.error for run in runs if run.error]
    for run in runs:
        for key, value in run.counts().items():
            total[key] += value
        failures += [{**item, 'class_name': f'{run.surface}:{item["class_name"]}'}
                     for item in run.record()['test_failures']]
    status = ('error' if errors else 'failed' if any(run.status == 'failed' for run in runs)
              else 'passed')
    return {**total, 'status': status, 'exit_code': 0 if status == 'passed' else 1,
            'duration_seconds': round(sum(run.duration_seconds for run in runs), 3),
            'test_failures': failures[:MAX_FAILURE_DETAILS], 'test_skips': [],
            'details_truncated': len(failures) > MAX_FAILURE_DETAILS,
            'tracked': None, 'missing_tests': None,
            'service_log': '', 'runner_log': '\n'.join(run.log for run in runs)[-LOG_LIMIT:],
            'error': '; '.join(errors)[:2000] if errors else None,
            'surfaces': [run.record() for run in runs]}


def clear(path: Path) -> None:
    shutil.rmtree(path, ignore_errors=True)
