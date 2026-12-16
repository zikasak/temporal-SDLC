"""The activity that finds out whether a delivery changed the runner code of a surface."""

import logging
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any

from temporalio import activity
from temporalio.exceptions import ApplicationError

from app.asyncio_utils import run_sync
from app.config import GENERATED_CODE_DIR
from app.delivery.workspace import SessionWorkspace
from app.surfaces import approvals, authored
from app.surfaces.descriptor import DESCRIPTOR_PATH, Descriptor, DescriptorError, parse
from app.surfaces.digest import digests

logger = logging.getLogger(__name__)

IGNORED = shutil.ignore_patterns('.git', 'node_modules', '__pycache__', '.venv', 'venv',
                                 'target', 'dist', 'build')


def read_descriptor(root: Path) -> Descriptor:
    """The surfaces the checkout at `root` declares; none when it has no descriptor or
    one that cannot be read."""
    path = root / DESCRIPTOR_PATH
    try:
        if path.is_symlink() or not path.is_file():
            return Descriptor()
        return parse(path.read_text(encoding='utf-8', errors='replace'))
    except (OSError, DescriptorError):
        return Descriptor()


def _overlay(checkout: Path, changes: Path | None, target: Path) -> None:
    """The repository as the delivery would push it: the checkout with the files the
    delivery's author wrote over it."""
    shutil.copytree(checkout, target, ignore=IGNORED, symlinks=True, dirs_exist_ok=True)
    if changes is not None and changes.is_dir():
        shutil.copytree(changes, target, ignore=IGNORED, symlinks=True, dirs_exist_ok=True)


def _changed(session_dir: Path,
             ) -> tuple[Descriptor, Descriptor, dict[str, Any], dict[str, Any]]:
    workspace = SessionWorkspace(session_dir)
    base = read_descriptor(workspace.checkout)
    with tempfile.TemporaryDirectory(dir=session_dir) as temporary:
        merged = Path(temporary) / 'branch'
        _overlay(workspace.checkout, workspace.service, merged)
        proposed = read_descriptor(merged)
        base_digests = digests(workspace.checkout, base)
        branch_digests = digests(merged, proposed)
    return base, proposed, base_digests, branch_digests


@activity.defn
async def runner_changes(session_id: str, workflow_id: str, full_name: str,
                         branch: str) -> list[dict[str, Any]]:
    """Which surfaces' runner code the delivery changed, as the SurfaceApproval entries of
    their branch digests (pending, or approved when the same files were approved before).

    The base branch's digests are recorded as seen, which is what the Settings page lists;
    a surface whose digest on the delivery's branch differs from the base branch's, or that
    the base branch does not have, is recorded as a delivery branch digest with the diff of
    its runner files against the last approved version."""
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,200}', session_id):
        raise ApplicationError('Invalid session ID', non_retryable=True)
    session_dir = GENERATED_CODE_DIR / session_id
    workspace = SessionWorkspace(session_dir)
    if not await run_sync(workspace.checkout.is_dir):
        return []
    base, proposed, base_digests, branch_digests = await run_sync(_changed, session_dir)
    for surface in base.surfaces:
        found = base_digests[surface.name]
        await approvals.record_seen(
            full_name=full_name, surface=surface.name, kind=surface.kind,
            description=surface.description, digest=found.digest, source='base_branch',
            branch=branch, files=found.files)
    entries: list[dict[str, Any]] = []
    for surface in proposed.surfaces:
        found = branch_digests[surface.name]
        before = base_digests.get(surface.name)
        if before is not None and before.digest == found.digest:
            continue
        row = await approvals.record_seen(
            full_name=full_name, surface=surface.name, kind=surface.kind,
            description=surface.description, digest=found.digest, source='delivery_branch',
            branch=branch, files=found.files, delivery_workflow_id=workflow_id)
        entries.append(approvals.view(row))
    logger.info('Delivery %s changed the runner code of %d surface(s)', workflow_id, len(entries))
    return entries


def _runner_tree(session_dir: Path, baseline: bool = False,
                 ) -> tuple[Descriptor, Descriptor, dict[str, Any], dict[str, Any], Path]:
    """The checkout and the delivery's candidate tree (the checkout with the files the
    delivery wrote over it), with the descriptor and runner digests of each. The candidate
    tree is left for the caller to remove.

    The digests are those of the runner files before the surfaces' new tests are laid
    over the tree: tests are the test author's, written inside tests_dir alone, and are not
    runner code the administrator approves. With `baseline` the tree is the repository as
    it is, the delivery's code left out, with the new tests: what a bugfix's new tests are
    shown to fail against before the fix."""
    workspace = SessionWorkspace(session_dir)
    base = read_descriptor(workspace.checkout)
    merged = Path(tempfile.mkdtemp(dir=session_dir, prefix='surfaces-'))
    try:
        if baseline:
            _overlay(workspace.checkout, None, merged)
        else:
            _overlay(workspace.checkout, workspace.service, merged)
        proposed = read_descriptor(merged)
        branch_digests = digests(merged, proposed)
        authored.overlay(workspace, proposed, merged)
    except BaseException:
        shutil.rmtree(merged, ignore_errors=True)
        raise
    return (base, proposed, digests(workspace.checkout, base), branch_digests, merged)


async def select_surfaces(full_name: str, names: list[str], base: Descriptor,
                          proposed: Descriptor, base_digests: dict[str, Any],
                          branch_digests: dict[str, Any]) -> tuple[list[Any], dict[str, str]]:
    """The surfaces to run, as the candidate tree declares them, and why some cannot: a
    surface runs from the base branch's descriptor and runner files, or from the delivery
    branch's when it changed them, but only once the administrator approved the digest of
    the files that would run (NFR-26, FR-340, FR-341)."""
    chosen: list[Any] = []
    refused: dict[str, str] = {}
    for name in names:
        before, after = base.get(name), proposed.get(name)
        if after is None:
            refused[name] = (f'Surface {name} is not declared in {DESCRIPTOR_PATH}'
                             + (' any more.' if before else '.'))
            continue
        digest = branch_digests[name].digest
        changed = before is None or base_digests[name].digest != digest
        if not await approvals.is_approved(full_name, name, digest):
            refused[name] = (
                f'The runner code of surface {name} '
                f'{"was changed by this delivery and " if changed else ""}'
                'is not approved by the administrator, so it was not run.')
            continue
        chosen.append(after)
    return chosen, refused


@activity.defn
async def verify_surfaces(session_id: str, full_name: str, names: list[str],
                          service_image: str | None = None,
                          baseline: bool = False) -> dict[str, Any]:
    """Run the runner of each of the surfaces the criteria were routed to against the
    delivery's candidate tree, and read the JUnit reports each wrote to $REPORT_DIR. An
    http surface is run beside the service image `service_image`, and only an http
    surface starts one. The result is a verification's: `passed` only when every surface
    passed."""
    from app import docker_agents
    from app.surfaces import runner

    if not re.fullmatch(r'[A-Za-z0-9_-]{1,200}', session_id):
        raise ApplicationError('Invalid session ID', non_retryable=True)
    if not names or len(names) > 20 or not all(isinstance(name, str) for name in names):
        raise ApplicationError('Invalid surfaces', non_retryable=True)
    if service_image is not None and not re.fullmatch(r'sha256:[0-9a-f]{64}', service_image):
        raise ApplicationError('Invalid service image ID', non_retryable=True)
    session_dir = GENERATED_CODE_DIR / session_id
    if not await run_sync(SessionWorkspace(session_dir).checkout.is_dir):
        raise ApplicationError('The repository checkout is unavailable', non_retryable=True)
    base, proposed, base_digests, branch_digests, tree = await run_sync(
        _runner_tree, session_dir, baseline)
    runs: list[runner.SurfaceRun] = []
    try:
        chosen, refused = await select_surfaces(
            full_name, list(dict.fromkeys(names)), base, proposed, base_digests,
            branch_digests)
        work = Path(tempfile.mkdtemp(dir=session_dir, prefix='surface-runs-'))
        try:
            async with docker_agents.keep_activity_alive('Running the surfaces'):
                for surface in chosen:
                    runs.append(await runner.run_surface(
                        session_id, tree, surface, work, service_image=service_image))
        finally:
            await run_sync(shutil.rmtree, work, ignore_errors=True)
    finally:
        await run_sync(shutil.rmtree, tree, ignore_errors=True)
    for name, why in refused.items():
        runs.append(runner.SurfaceRun(surface=name, kind='command', error=why))
    result = runner.combine(runs)
    result['session_id'] = session_id
    result['path'] = ''
    logger.info('Surfaces verified (session=%s, status=%s, surfaces=%s)', session_id,
                result['status'], names)
    return result


MAX_SURFACE_FILES = 200
MAX_SURFACE_FILE_CHARS = 200_000
SMOKE_ERROR_CHARS = 600


def _smoke_tree(session_dir: Path, files: dict[str, str]) -> tuple[Path, Descriptor]:
    """The checkout with the drafted surface files written over it, and the descriptor
    they declare. The caller removes the tree."""
    from app.delivery.contract import ContractError, write_surface_files

    workspace = SessionWorkspace(session_dir)
    tree = Path(tempfile.mkdtemp(dir=session_dir, prefix='smoke-'))
    try:
        shutil.copytree(workspace.checkout, tree, ignore=IGNORED, symlinks=True,
                        dirs_exist_ok=True)
        try:
            write_surface_files(tree, files)
        except ContractError as exc:
            raise ApplicationError(str(exc), non_retryable=True) from exc
        return tree, read_descriptor(tree)
    except BaseException:
        shutil.rmtree(tree, ignore_errors=True)
        raise


@activity.defn
async def smoke_test_surfaces(session_id: str, surface_files: dict[str, str],
                              surfaces: list[dict[str, Any]]) -> dict[str, Any]:
    """Build each drafted command surface's runner image and run it through the trusted
    runner path in the sandbox, with the drafted files over the checkout and without
    waiting for approval; it must produce JUnit output. A surface that fails is
    `excluded`: removed from the files, with its error. An http surface is run by the
    delivery's own verification of its contract tests, so it is not run here.

    Returns the updated `surfaces` (OnboardingSurface entries), the `surface_files` without
    the excluded surfaces and `result`, the runs of the surfaces that passed as one
    verification result."""
    from app import docker_agents
    from app.surfaces import drafting, runner

    if not re.fullmatch(r'[A-Za-z0-9_-]{1,200}', session_id):
        raise ApplicationError('Invalid session ID', non_retryable=True)
    if (len(surface_files) > MAX_SURFACE_FILES or not all(
            isinstance(path, str) and isinstance(text, str) and len(text) <= MAX_SURFACE_FILE_CHARS
            for path, text in surface_files.items())):
        raise ApplicationError('Invalid surface files', non_retryable=True)
    session_dir = GENERATED_CODE_DIR / session_id
    if not await run_sync(SessionWorkspace(session_dir).checkout.is_dir):
        raise ApplicationError('The repository checkout is unavailable', non_retryable=True)
    tree, descriptor = await run_sync(_smoke_tree, session_dir, surface_files)
    runs: dict[str, runner.SurfaceRun] = {}
    try:
        work = Path(tempfile.mkdtemp(dir=session_dir, prefix='smoke-runs-'))
        try:
            async with docker_agents.keep_activity_alive('Smoke-testing the drafted surfaces'):
                for surface in descriptor.surfaces:
                    if surface.kind == 'http':
                        continue
                    runs[surface.name] = await runner.run_surface(
                        session_id, tree, surface, work)
        finally:
            await run_sync(shutil.rmtree, work, ignore_errors=True)
    finally:
        await run_sync(shutil.rmtree, tree, ignore_errors=True)
    excluded: set[str] = set()
    updated: list[dict[str, Any]] = []
    for item in surfaces:
        entry = dict(item)
        run = runs.get(str(entry.get('name')))
        declared = descriptor.get(str(entry.get('name')))
        if run is None and declared is None and entry.get('kind') != 'http':
            # Left out of the descriptor as invalid: it cannot be smoke-tested.
            run = runner.SurfaceRun(
                surface=str(entry.get('name')), kind='command',
                error=descriptor.problems.get(str(entry.get('name')),
                                              'The surface is not in the descriptor.'))
        if run is not None:
            failed = run.status != 'passed'
            counts = run.counts()
            why = run.error or (f'The smoke test failed: {counts["failures"] + counts["errors"]} '
                                'test(s) did not pass.')
            entry.update(smoke_test='failed' if failed else 'passed', excluded=failed,
                         error=why[:SMOKE_ERROR_CHARS] if failed else None)
            if failed:
                excluded.add(run.surface)
        updated.append(entry)
    # A surface that failed is excluded even when the caller listed no entry for it (a
    # delivery running its onboarded surfaces again): its files are left out of the result.
    excluded |= {name for name, run in runs.items() if run.status != 'passed'}
    survivors = [run for name, run in runs.items() if name not in excluded]
    result = runner.combine(survivors) if survivors else None
    logger.info('Surfaces smoke-tested (session=%s, passed=%d, excluded=%s)', session_id,
                len(survivors), sorted(excluded))
    return {'surfaces': updated, 'surface_files': drafting.without(surface_files, excluded),
            'result': result}


@activity.defn
async def stage_surface_files(session_id: str, surface_files: dict[str, str]) -> int:
    """Write the surface files an onboarding drafted into the session's workspace, where the
    code review reads them as the delivery's changes; publication writes the same files into
    the repository. Returns how many were written."""
    from app.delivery.contract import ContractError, write_surface_files

    if not re.fullmatch(r'[A-Za-z0-9_-]{1,200}', session_id):
        raise ApplicationError('Invalid session ID', non_retryable=True)
    if (len(surface_files) > MAX_SURFACE_FILES or not all(
            isinstance(path, str) and isinstance(text, str) and len(text) <= MAX_SURFACE_FILE_CHARS
            for path, text in surface_files.items())):
        raise ApplicationError('Invalid surface files', non_retryable=True)
    target = SessionWorkspace(GENERATED_CODE_DIR / session_id).drafted_surfaces

    def write() -> None:
        shutil.rmtree(target, ignore_errors=True)
        target.mkdir(parents=True)
        try:
            write_surface_files(target, surface_files)
        except ContractError as exc:
            raise ApplicationError(str(exc), non_retryable=True) from exc

    await run_sync(write)
    return len(surface_files)
