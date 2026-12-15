"""Surface test policies: the author of a declared surface's tests is shown the surface's
tests, its runner files, authoring instructions and contract (the last three to read
only), and only files inside the surface's `tests_dir` are taken back (NFR-24). The code
the tests are held to never reaches it."""
import json
import logging
import re
import tempfile
from functools import partial
from pathlib import Path
from typing import Any

from temporalio import activity
from temporalio.exceptions import ApplicationError

from app.agent_workflows.contracts import on_demand_contracts, write_contracts
from app.agent_workflows.host import (
    StageInputs, StageSpec, WorkTarget, copy_regular_files, run_stage,
)
from app.asyncio_utils import async_context, run_sync
from app.config import GENERATED_CODE_DIR
from app.delivery.workspace import SessionWorkspace
from app.docker_agents import AgentImageBuild, default_agent_image
from app.languages import get_language
from app.requirements.document import without_repeated_tables
from app.settings.models import DEFAULT_CONTRACT_EMBED_CHARS
from app.surfaces import authored
from app.surfaces.activities import read_descriptor
from app.surfaces.descriptor import Surface
from app.surfaces.registry import get_kind

logger = logging.getLogger(__name__)

WORKSPACE = 'repository'
OUTPUT_DIR = 'files'
SURFACE_FILE = 'surface.json'
NAME = re.compile(r'[a-z0-9][a-z0-9_-]{0,39}')


def artifact_subdir(name: str) -> str:
    """Where the stage of surface `name` keeps its artifacts and published output."""
    return f'surface-tests/{name}'


def declared_surface(session_dir: Path, context: dict[str, Any]) -> Surface:
    """The surface the stage writes tests for, as the repository's base branch declares it."""
    name = context.get('surface')
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise ApplicationError('Invalid surface', non_retryable=True)
    workspace = SessionWorkspace(session_dir)
    if not workspace.checkout.is_dir():
        raise ApplicationError('The repository checkout is unavailable', non_retryable=True)
    surface = read_descriptor(workspace.checkout).get(name)
    if surface is None:
        raise ApplicationError(f'Surface {name} is not declared in the repository.',
                               non_retryable=True)
    return surface


def tests_tree(workspace: SessionWorkspace, surface: Surface) -> Path:
    """The surface's tests as their author last published them, or the repository's."""
    published = workspace.surface_tests(surface.name)
    return published if published.is_dir() else workspace.checkout


# The directory a repository keeps platform files in, which holds no application code.
PLATFORM_DIR = '.sdlc'


def _inside(path: str, directory: str | None) -> bool:
    return bool(directory) and (path == directory or path.startswith(f'{directory}/'))


def reference_file(surface: Surface, relative: Path) -> bool:
    """A file the author reads but never changes: the runner file, the run script, the
    authoring instructions and the contract directory. The directory the runner sits in
    is shown only where it holds nothing but platform files (under `.sdlc/`): a runner
    beside the code (`cli/Dockerfile`) would hand the author the code its tests are held
    to."""
    path = relative.as_posix()
    if authored.owns(surface, relative):
        return False
    if path in (surface.runner, surface.run, surface.authoring):
        return True
    if _inside(path, surface.contract_dir):
        return True
    runner_dir = surface.runner_dir
    return _inside(runner_dir, PLATFORM_DIR) and _inside(path, runner_dir)


def surface_info(surface: Surface) -> dict[str, Any]:
    return {'name': surface.name, 'kind': surface.kind, 'description': surface.description,
            'tests_dir': surface.tests_dir, 'test_glob': surface.test_glob,
            'runner': surface.runner, 'run': surface.run, 'authoring': surface.authoring,
            'contract_dir': surface.contract_dir}


def prepare_inputs(surface: Surface, session_dir: Path, context: dict[str, Any], *,
                   embed_chars: int = DEFAULT_CONTRACT_EMBED_CHARS) -> StageInputs:
    workspace = SessionWorkspace(session_dir)
    if not context.get('repository') or not workspace.checkout.is_dir():
        raise ApplicationError('The repository checkout is unavailable', non_retryable=True)
    tests = tests_tree(workspace, surface)
    context = {**without_repeated_tables(context), 'surface': surface_info(surface)}
    index, files = on_demand_contracts(context, len(json.dumps(context)), embed_chars) or (
        context, {})
    language = context.get('language')
    try:
        build_dirs = list(get_language(language).build_dirs) if language else []
    except Exception:  # noqa: BLE001 - a surface's tests need no language
        build_dirs = []

    def populate(target: Path) -> None:
        root = target / WORKSPACE
        copy_regular_files(workspace.checkout, root,
                           include=partial(reference_file, surface))
        authored.copy_owned(tests, root, surface)
        (target / SURFACE_FILE).write_text(json.dumps(surface_info(surface)))
        (target / 'language.json').write_text(json.dumps(
            {'name': language or '', 'build_dirs': build_dirs}))
        if files:
            write_contracts(target, files)

    return StageInputs(context=index, populate=populate)


def copy_surface_tests(surface: Surface, output: Path, clean: Path) -> None:
    """The author's output as published: the files of its tests_dir and nothing else."""
    authored.copy_owned(output, clean, surface)


def _files(surface: Surface, root: Path) -> dict[str, bytes]:
    if not root.is_dir():
        return {}
    return {item.relative_to(root).as_posix(): item.read_bytes() for item in root.rglob('*')
            if item.is_file() and not item.is_symlink()
            and authored.owns(surface, item.relative_to(root))}


def changed_tests(surface: Surface, before: Path, after: Path) -> list[str]:
    """The files of the surface's tests `after` adds to, changes in or removes from `before`."""
    old, new = _files(surface, before), _files(surface, after)
    return sorted(name for name in old.keys() | new.keys() if old.get(name) != new.get(name))


def validate_output(surface: Surface, before: Path, context: dict[str, Any],
                    clean: Path) -> None:
    files = _files(surface, clean)
    if not any(authored.is_test_file(surface, Path(name)) for name in files):
        raise RuntimeError(
            f'The surface has no test file matching {surface.test_glob} in {surface.tests_dir}')
    # New tests are what a first run is for; a repair may find the tests right.
    if not context.get('repair') and not changed_tests(surface, before, clean):
        raise RuntimeError('The surface test author wrote no test')


def stage(surface: Surface, before: Path, context: dict[str, Any]) -> StageSpec:
    return StageSpec(
        role='test_generation', artifact_subdir=artifact_subdir(surface.name),
        workspace_name=WORKSPACE, output_subdir=OUTPUT_DIR,
        heartbeat=f'Writing the tests of surface {surface.name}',
        # The tests are published as files and run by the surface's own runner.
        image_label=None, image_build=image(),
        prepare_inputs=partial(prepare_inputs, surface),
        sanitize_output=partial(copy_surface_tests, surface),
        validate_output=partial(validate_output, surface, before, context),
        work=lambda context: WorkTarget(f'surface-tests-{surface.name}',
                                        partial(authored.owns, surface)),
        owns=partial(authored.owns, surface),
    )


def image() -> AgentImageBuild:
    """The agent image of the surface test author: the test side's settings, its own agent."""
    import dataclasses

    build = default_agent_image('test_generation', WORKSPACE)
    return dataclasses.replace(build, build_args={**build.build_args,
                                                  'AGENT_ROLE': 'surface_tests'})


@activity.defn
async def write_surface_tests(session_id: str, context: dict[str, Any]) -> dict[str, Any]:
    """Activity 'write_surface_tests': run the author of one declared surface's tests.
    Returns the stage result with the files it `changed` in the surface's tests_dir and the
    `surface`'s name, or the `questions` it asked."""
    session_dir = GENERATED_CODE_DIR / session_id
    surface = await run_sync(declared_surface, session_dir, context)
    if get_kind(surface.kind).name == 'http':
        raise ApplicationError('An http surface is tested by the contract tests',
                               non_retryable=True)
    workspace = SessionWorkspace(session_dir)
    async with async_context(tempfile.TemporaryDirectory, dir=GENERATED_CODE_DIR) as temporary:
        before = Path(temporary) / 'before'
        await run_sync(authored.copy_owned, tests_tree(workspace, surface), before, surface)
        result = await run_stage(stage(surface, before, context), session_id, context,
                                 GENERATED_CODE_DIR)
        if 'questions' in result or 'provider_limit' in result:
            return result
        changed = await run_sync(changed_tests, surface, before, Path(result['path']))
    return {**result, 'surface': surface.name, 'changed': changed}

