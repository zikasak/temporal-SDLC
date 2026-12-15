"""Unit test policies: the author of the repository's own unit tests is shown those tests,
the build and test configuration of each part and stubs of the sources at their paths, and
only unit test files are taken back. The implementation's sources never reach it: the
stubs are made from them by a trusted tool (tools/unit_stubs.py), without an LLM."""
import dataclasses
import fnmatch
import json
import logging
import shutil
import tempfile
from functools import partial
from pathlib import Path
from typing import Any

from temporalio import activity
from temporalio.exceptions import ApplicationError

from app import docker_agents
from app.agent_workflows.contracts import on_demand_contracts, write_contracts
from app.agent_workflows.host import (
    ANSWERS_KEY, RESUME_KEY, StageInputs, StageSpec, WorkTarget, copy_regular_files, run_stage, delivery_language,
    write_language,
)
from app.asyncio_utils import async_context, run_sync
from app.config import GENERATED_CODE_DIR
from app.delivery.workspace import SessionWorkspace
from app.docker_agents import default_agent_image
from app.implementation.activities import CHECKS_SCRIPT, is_service_file, is_unit_test_file
from app.languages import Language
from app.requirements.document import without_repeated_tables
from app.settings.models import DEFAULT_CONTRACT_EMBED_CHARS

logger = logging.getLogger(__name__)

WORKSPACE = 'repository'
ARTIFACT_DIR = 'unit-tests'
OUTPUT_DIR = 'files'
# The stubs the trusted tool made of the sources for the author's next run.
STUBS_FILE = 'stubs.json'
TOOLS = Path(__file__).resolve().parent / 'tools'
TOOL_REPORT = '/tmp/unit-stubs.json'
TOOL_TIMEOUT = 900
# The sources the tool stubs, by suffix; any other source never reaches the author.
STUBBED_SUFFIXES = ('.py', '.java', '.ts', '.tsx', '.mts', '.cts', '.js', '.jsx', '.mjs',
                    '.cjs')

# The build and test configuration of each part the author is shown, per toolchain:
# what the tests need to be built and run, never a source file.
CONFIG_NAMES = {
    # Maven.
    'pom.xml', 'mvnw', 'mvnw.cmd',
    # Node.js.
    'package.json', 'package-lock.json', 'pnpm-lock.yaml', 'pnpm-workspace.yaml',
    'yarn.lock', '.npmrc',
    # Python.
    'pyproject.toml', 'setup.cfg', 'pytest.ini', 'tox.ini',
}
CONFIG_PATTERNS = ('requirements*.txt', 'tsconfig*.json', 'vitest.config.*',
                   'jest.config.*', 'vite.config.*', 'cypress.config.*',
                   'playwright.config.*')
# Maven's wrapper settings.
CONFIG_DIRS = {'.mvn'}


def is_config_file(language: Language, relative: Path) -> bool:
    """A build or test configuration file of a part, or the repository's checks script."""
    if not is_service_file(language, relative) or is_unit_test_file(language, relative):
        return False
    return (relative == CHECKS_SCRIPT or relative.name in CONFIG_NAMES
            or any(fnmatch.fnmatchcase(relative.name, pattern) for pattern in CONFIG_PATTERNS)
            or any(part in CONFIG_DIRS for part in relative.parts[:-1]))


def is_stubbed_source(language: Language, relative: Path) -> bool:
    """A source file the author is shown only as a stub."""
    return (is_service_file(language, relative) and not is_config_file(language, relative)
            and relative.name.endswith(STUBBED_SUFFIXES))


def sources_tree(workspace: SessionWorkspace) -> Path:
    """The code the tests are held to: the implementation as its author last published it,
    or the repository's when this delivery has none."""
    return workspace.service if workspace.service.is_dir() else workspace.checkout


def tests_tree(workspace: SessionWorkspace) -> Path:
    """The unit tests as their author last published them, or the repository's."""
    return workspace.unit_tests if workspace.unit_tests.is_dir() else workspace.checkout


def read_stubs(report: str, language: Language) -> dict[str, Any]:
    """The tool's report, keeping only stubs of source files at safe paths."""
    data = json.loads(report)
    stubs = {name: text for name, text in (data.get('stubs') or {}).items()
             if isinstance(name, str) and isinstance(text, str)
             and not Path(name).is_absolute() and '..' not in Path(name).parts
             and is_stubbed_source(language, Path(name))}
    return {'stubs': stubs, 'skipped': [str(item) for item in data.get('skipped') or []],
            'errors': [str(item) for item in data.get('errors') or []]}


def _tool_workspace(language: Language, sources: Path, target: Path) -> None:
    copy_regular_files(sources, target / 'repository',
                       include=partial(is_stubbed_source, language))
    copy_regular_files(TOOLS, target / 'tools', include=lambda relative: True)


def image(language: Language) -> docker_agents.AgentImageBuild:
    """The agent image of the unit test author: the test side's settings, its own agent."""
    build = default_agent_image('test_generation', WORKSPACE)
    return dataclasses.replace(build, dockerfile=language.agent_dockerfile, build_args={
        **build.build_args, 'AGENT_ROLE': 'unit_tests'})


async def make_stubs(language: Language, session_id: str, session_dir: Path) -> dict[str, Any]:
    """Stubs of the code the tests are held to, by the trusted tool in the agent image
    without a network; none when it cannot run, so the author works without them."""
    workspace = SessionWorkspace(session_dir)
    artifact_dir = session_dir / ARTIFACT_DIR
    await run_sync(artifact_dir.mkdir, parents=True, exist_ok=True)
    try:
        async with async_context(tempfile.TemporaryDirectory, dir=artifact_dir) as temporary:
            tool = Path(temporary) / 'workspace'
            await run_sync(_tool_workspace, language, sources_tree(workspace), tool)
            report = await docker_agents.run_tool(
                'test_generation', session_id, tool,
                f'python3 /workspace/tools/unit_stubs.py /workspace/repository {TOOL_REPORT}',
                TOOL_REPORT, artifact_dir / 'stubs.log', image_build=image(language),
                workdir='repository', timeout=TOOL_TIMEOUT)
        stubs = await run_sync(read_stubs, report, language)
    except Exception as exc:
        logger.warning('No stubs of the sources of session %s: %s', session_id, exc)
        stubs = {'stubs': {}, 'skipped': [], 'errors': [f'The stubs could not be made: {exc}'[:500]]}
    await run_sync((artifact_dir / STUBS_FILE).write_text, json.dumps(stubs), encoding='utf-8')
    return stubs


def prepare_inputs(language: Language, session_dir: Path, context: dict[str, Any], *,
                   embed_chars: int = DEFAULT_CONTRACT_EMBED_CHARS) -> StageInputs:
    workspace = SessionWorkspace(session_dir)
    if not context.get('repository') or not workspace.checkout.is_dir():
        raise ApplicationError('The repository checkout is unavailable', non_retryable=True)
    stubs_file = session_dir / ARTIFACT_DIR / STUBS_FILE
    stubs = (json.loads(stubs_file.read_text(encoding='utf-8')) if stubs_file.is_file()
             else {'stubs': {}, 'skipped': [], 'errors': []})
    sources, tests = sources_tree(workspace), tests_tree(workspace)
    context = without_repeated_tables(context)
    unstubbed = sorted(
        item.relative_to(sources).as_posix() for item in sources.rglob('*')
        if item.is_file() and is_service_file(language, item.relative_to(sources))
        and not is_config_file(language, item.relative_to(sources))
        and item.relative_to(sources).as_posix() not in stubs['stubs'])
    if unstubbed:
        # The author knows what exists that it cannot read, such as resources, assets or
        # sources the tool could not stub.
        context = {**context, 'sources_without_stubs': unstubbed[:500]}
    index, files = on_demand_contracts(context, len(json.dumps(context)), embed_chars) or (context, {})

    def populate(target: Path) -> None:
        root = target / WORKSPACE
        copy_regular_files(tests, root, include=partial(is_unit_test_file, language))
        copy_regular_files(sources, root, include=partial(is_config_file, language))
        for name, text in stubs['stubs'].items():
            destination = root / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_text(text, encoding='utf-8')
        write_language(target, language)
        if files:
            write_contracts(target, files)

    return StageInputs(context=index, populate=populate)


def copy_unit_tests(language: Language, output: Path, clean: Path) -> None:
    """The author's output as published: its unit test files and nothing else."""
    copy_regular_files(output, clean, include=partial(is_unit_test_file, language))


def _unit_test_files(language: Language, root: Path) -> dict[str, bytes]:
    if not root.is_dir():
        return {}
    return {item.relative_to(root).as_posix(): item.read_bytes() for item in root.rglob('*')
            if item.is_file() and not item.is_symlink()
            and is_unit_test_file(language, item.relative_to(root))}


def changed_tests(language: Language, before: Path, after: Path) -> list[str]:
    """The unit test files `after` adds to, changes in or removes from `before`."""
    old, new = _unit_test_files(language, before), _unit_test_files(language, after)
    return sorted(name for name in old.keys() | new.keys() if old.get(name) != new.get(name))


def validate_output(language: Language, before: Path, context: dict[str, Any],
                    clean: Path) -> None:
    # A task about the tests has to change them; a repair may find the tests right.
    if context.get('brief') and not context.get('repair') and not changed_tests(
            language, before, clean):
        raise RuntimeError('The unit test author changed no unit test')


def stage(language: Language, before: Path, context: dict[str, Any]) -> StageSpec:
    return StageSpec(
        role='test_generation', artifact_subdir=ARTIFACT_DIR, workspace_name=WORKSPACE,
        output_subdir=OUTPUT_DIR, heartbeat='Writing unit tests',
        # Unit tests are published as files and run by the repository's checks.
        image_label=None, image_build=image(language),
        prepare_inputs=partial(prepare_inputs, language),
        sanitize_output=partial(copy_unit_tests, language),
        validate_output=partial(validate_output, language, before, context),
        work=lambda context: WorkTarget('unit-tests', partial(is_unit_test_file, language)),
        owns=partial(is_unit_test_file, language),
    )


@activity.defn
async def write_unit_tests(session_id: str, context: dict[str, Any]) -> dict[str, Any]:
    """Activity 'write_unit_tests': stub the sources, then run the unit test author.
    Returns the stage result with the unit test files it `changed`, or the `questions`
    it asked."""
    language = delivery_language(context.get('language'))
    session_dir = GENERATED_CODE_DIR / session_id
    workspace = SessionWorkspace(session_dir)
    # What its output is compared with: the tests as the author's last run left them.
    async with async_context(tempfile.TemporaryDirectory, dir=GENERATED_CODE_DIR) as temporary:
        before = Path(temporary) / 'before'
        await run_sync(copy_regular_files, tests_tree(workspace), before,
                       include=partial(is_unit_test_file, language))
        if not context.get(ANSWERS_KEY) and not context.get(RESUME_KEY):
            # A continued agent keeps the stubs it was started with.
            await make_stubs(language, session_id, session_dir)
        result = await run_stage(stage(language, before, context), session_id, context,
                                 GENERATED_CODE_DIR)
        if 'questions' in result or 'provider_limit' in result:
            return result
        changed = await run_sync(changed_tests, language, before, Path(result['path']))
    return {**result, 'changed': changed}

