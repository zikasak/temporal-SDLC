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
from app.surfaces import approvals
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


def _overlay(checkout: Path, changes: Path, target: Path) -> None:
    """The repository as the delivery would push it: the checkout with the files the
    delivery's author wrote over it."""
    shutil.copytree(checkout, target, ignore=IGNORED, symlinks=True, dirs_exist_ok=True)
    if changes.is_dir():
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
