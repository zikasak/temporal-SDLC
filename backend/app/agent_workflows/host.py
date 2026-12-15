"""Host-only prepare/run/build/publish lifecycle with explicit stage policies."""
import base64
import json
import logging
import os
import re
import shutil
import tempfile
import uuid
import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, cast

from temporalio.exceptions import ApplicationError

from app import config, docker_agents
from app.agent_workflows.separation import for_author
from app.asyncio_utils import async_context, run_sync
from app.languages import Language, UnsupportedLanguage, get_language, neutral_language
from app.settings import build_cache
from app.settings.endpoint import EndpointError
from app.settings.storage import get_agent_settings
from app.tracing import trace_operation
from app.temporal.tracing import activity_metadata

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class StageInputs:
    context: dict[str, Any]
    populate: Callable[[Path], None]


@dataclass(frozen=True)
class WorkTarget:
    """Where a stage's output belongs in the repository, for its work refs: the files
    `include` selects of it, placed at `prefix`."""
    stage: str
    include: Callable[[Path], bool]
    prefix: str = ''


@dataclass(frozen=True)
class StageSpec:
    role: str
    artifact_subdir: str
    workspace_name: str
    output_subdir: str
    heartbeat: str
    # What the image built from the output is called; None for an output that is
    # published as files only.
    image_label: str | None
    image_build: docker_agents.AgentImageBuild
    # Called with the session directory and the context, and with the keyword
    # embed_chars: the longest contracts it embeds whole (AgentSettings.contract_embed_chars).
    prepare_inputs: Callable[..., StageInputs]
    sanitize_output: Callable[[Path, Path], None]
    validate_output: Callable[[Path], None]
    # Reads, from the agent's raw output, a result that takes the place of the stage's
    # output, such as a test author's finding that nothing it could write can test a
    # criterion. None goes on to sanitize, validate and publish the output.
    declined_result: Callable[[Path], dict[str, Any] | None] | None = None
    # Builds the image of the sanitized output (given with the build log's path) and
    # returns its ID, in place of building the output as it is: for a runner that needs
    # more than the output, such as the code its tests run in-process.
    build_output: Callable[[Path, Path], Awaitable[str]] | None = None
    # Where the output belongs in the session's repository, given the stage's context:
    # every run's output is saved to the repository's work refs (app.github.work_refs),
    # and a published output missing on this worker is restored from them. None for a
    # stage that changes nothing of the project.
    work: Callable[[dict[str, Any]], WorkTarget | None] | None = None
    # The repository paths that are the author's own side (the code, or one kind of
    # tests): the text of its `repair` entry keeps only their diffs, and no quoted source
    # (app.agent_workflows.separation). None for an author that sees every side.
    owns: Callable[[Path], bool] | None = None
    # Whether the stage's agent, given its context, gets a Docker daemon of its own
    # (docker_agents.DockerDaemon), on a worker with AGENT_DOCKER_DAEMON. None for never.
    docker_daemon: Callable[[dict[str, Any]], bool] | None = None
    # Reads, from the agent's raw output once the sanitized output is valid, files beside
    # it that correct the stage's inputs, such as the docstrings of the contract it was
    # given; returns what applies them once the output is built, or None when there are
    # none. Raises RuntimeError for a correction the stage may not make.
    input_corrections: Callable[[Path], Callable[[], None] | None] | None = None


# The language's authoring instructions, placed beside the agent's project.
LANGUAGE_FILENAME = 'language.json'
# Context entry with the user's answers, which continues the stage's paused agent.
ANSWERS_KEY = 'answers'
# Context entry that continues the stage's agent that its provider's limits stopped.
RESUME_KEY = 'resume_after_limit'


def session_language(name: str | None) -> Language:
    """The registered language of a session, or a failure no retry can fix."""
    try:
        return get_language(name)
    except UnsupportedLanguage as exc:
        raise ApplicationError(str(exc), non_retryable=True) from exc


def delivery_language(name: str | None) -> Language:
    """The language of a delivery's agents: the registered language of a session, or, for a
    project that has none because it has no http surface (an app or command-line tool in any
    language, NFR-23), the language-neutral setup."""
    if not (name or '').strip():
        return neutral_language()
    return session_language(name)


def write_language(workspace: Path, language: Language, **details: object) -> None:
    """Tell the container's agent what the session's language requires of it; the
    `details` are JSON values."""
    (workspace / LANGUAGE_FILENAME).write_text(json.dumps({
        'name': language.name, 'build_dirs': list(language.build_dirs), **details}))


def copy_file(source: Path, destination: Path) -> None:
    """Copy contents and whether the file is executable (a build helper such as mvnw
    must stay runnable), but no other permission or ownership bits."""
    shutil.copyfile(source, destination)
    destination.chmod(0o755 if source.stat().st_mode & 0o111 else 0o644)


def copy_regular_files(source: Path, target: Path, *,
                       include: Callable[[Path], bool]) -> None:
    """Copy selected regular files, never symlinks or files under linked directories."""
    target.mkdir(parents=True, exist_ok=True)
    for item in source.rglob('*'):
        relative = item.relative_to(source)
        if not include(relative):
            continue
        if item.is_symlink() or any(parent.is_symlink() for parent in item.parents):
            continue
        if item.is_file():
            destination = target / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            copy_file(item, destination)


_cache_export: bool | None = None


async def cache_export_supported() -> bool:
    """Whether the worker's Docker daemon can export a build cache to a registry: only
    with the containerd image store, the default of a daemon first started on Docker 29."""
    global _cache_export
    if _cache_export is None:
        try:
            status = await docker_agents.docker('info', '--format', '{{json .DriverStatus}}',
                                                timeout=60)
        except Exception:
            return False
        _cache_export = 'io.containerd.snapshotter' in status
        if not _cache_export:
            logger.warning('The worker\'s Docker daemon keeps images without the containerd '
                           'image store, so its builds write no build cache to the registry')
    return _cache_export


def _docker_config(directory: Path, registry: build_cache.BuildCacheRegistry) -> None:
    """A Docker client configuration in `directory`, logged in to `registry`."""
    # The CLI plugins, buildx among them, stay where the worker's own configuration has
    # them: without buildx, `docker build` is the legacy builder, which exports no cache.
    home = Path(os.environ.get('DOCKER_CONFIG') or Path.home() / '.docker')
    config: dict[str, Any] = {'cliPluginsExtraDirs': [str(home / 'cli-plugins')]}
    if registry.username and registry.password:
        auth = base64.b64encode(f'{registry.username}:{registry.password}'.encode()).decode()
        docker_agents.remember_secret(auth)
        docker_agents.remember_secret(registry.password)
        config['auths'] = {registry.host: {'auth': auth}}
    path = directory / 'config.json'
    path.write_text(json.dumps(config))
    path.chmod(0o600)


async def build_image(context: Path, label: str, log_path: Path,
                      build_args: dict[str, str] | None = None, pull: bool = True,
                      cache: tuple[build_cache.BuildCacheRegistry, str] | None = None) -> str:
    """Build the image of a sanitized source tree and return its immutable ID. Without
    `pull`, its base is the copy the worker pulled ahead (docker_agents.ensure_image).
    With `cache`, a registry and a repository (`owner/name`), the build reads and writes
    that repository's build cache there, which agents read (docker_agents.DockerDaemon);
    a cache it cannot reach or write never fails the build."""
    iid = context.parent / 'image-id'
    arguments = [argument for key, value in (build_args or {}).items()
                 for argument in ('--build-arg', f'{key}={value}')]
    if not pull:
        arguments.append('--pull=false')
    async with async_context(tempfile.TemporaryDirectory) as configuration:
        environment = None
        if cache is not None and await cache_export_supported():
            registry, repository = cache
            ref = registry.cache_ref(repository)
            arguments += ['--cache-from', f'type=registry,ref={ref}',
                          '--cache-to', f'type=registry,ref={ref},mode=max,ignore-error=true']
            await run_sync(_docker_config, Path(configuration), registry)
            # This build's own client configuration: the login reaches no other command.
            environment = {**os.environ, 'DOCKER_CONFIG': configuration}
        await docker_agents.docker('build', *arguments, '--iidfile', str(iid), str(context),
                                   log_path=log_path, env=environment)
    image_id = (await run_sync(iid.read_text)).strip()
    if not re.fullmatch(r'sha256:[0-9a-f]{64}', image_id):
        raise RuntimeError(f'Docker returned an invalid {label} image ID')
    return image_id


def publish_manifest(artifact_dir: Path, result: dict[str, Any]) -> None:
    """Replace the stage's image.json in one step, so a reader never sees half of it."""
    manifest = artifact_dir / f'{uuid.uuid4().hex}.json'
    manifest.write_text(json.dumps(result, indent=2))
    os.replace(manifest, artifact_dir / 'image.json')


def paused_result(session_id: str, paused: docker_agents.AgentPaused) -> dict[str, Any]:
    """What a stage returns when its agent asked the user something."""
    return {'session_id': session_id, 'questions': paused.questions}


def limited_result(session_id: str, limited: docker_agents.AgentLimited) -> dict[str, Any]:
    """What a stage returns when its agent's provider refused it for its limits: the stage
    workflow waits, then continues the agent with RESUME_KEY in the context."""
    return {'session_id': session_id, 'provider_limit': limited.report}


async def _work_token() -> tuple[str, str]:
    """The GitHub token, and the commit author, of the work refs."""
    from app.temporal.activities import _github_token
    token, connection = await _github_token()
    bot = f"{connection['app_slug']}[bot]"
    return token, f"{bot}\n{connection['bot_user_id']}+{bot}@users.noreply.github.com"


# The prompt of every LLM-written commit message: the work-in-progress commits of the
# `wip/` branches and the published commits alike, so that both read alike.
WORK_MESSAGE_PROMPT = """Write the Git commit message of a commit of a
code-generating pipeline's {stage} stage ({status}), from its diff below. The first line is
the subject: at most 72 characters, imperative mood, naming what changed. Then an empty
line and at most five short lines on what changed and why. Plain text only, nothing else.

{diff}"""
WORK_MESSAGE_SECONDS = 60


async def _work_message(role: str, stage: str, status: str, diff: str) -> str | None:
    """The LLM's commit message of the stage's work; None when it could not write one in
    time. Never waits for a provider's limits: the fallback message is used instead."""
    from langchain_core.messages import HumanMessage
    from app.llm.graph import native_session
    from app.llm.model import get_model, one_shot
    from app.settings.models import WorkflowType
    try:
        # A role without settings of its own, which raises, writes with the review's.
        model = await get_model(cast(WorkflowType, role))
    except Exception:
        model = await get_model('review')
    model = one_shot(model)
    async with asyncio.timeout(WORK_MESSAGE_SECONDS):
        async with native_session(model):
            reply = await model.ainvoke([HumanMessage(content=WORK_MESSAGE_PROMPT.format(
                stage=stage, status=status, diff=diff))])
    return str(getattr(reply, 'text', None) or getattr(reply, 'content', '') or '') or None


async def save_stage_work(stage: StageSpec, session_dir: Path, context: dict[str, Any],
                          tree: Path, status: str, published: bool = False) -> None:
    """Save `tree`, the stage's output, to the session repository's work refs; never fails."""
    from app.github import work_refs
    try:
        target = stage.work(context) if stage.work else None
        if target is None:
            return
        await work_refs.save_work(
            session_dir, session_dir.name, target.stage, tree, target.include,
            prefix=target.prefix, status=status, published=published, token=_work_token,
            write_message=partial(_work_message, stage.role))
    except Exception as exc:
        logger.warning('The %s work of session %s was not saved: %s', stage.role,
                       session_dir.name, exc)


async def restore_stage_project(stage: StageSpec, session_dir: Path, context: dict[str, Any],
                                project: Path) -> bool:
    """Make the agent's freshly populated `project` what the stage's last run left, as its
    `latest` work ref holds it: the files the stage's work covers are those saved, files it
    had deleted are deleted again, and files outside it stay as populated. True when it was
    restored."""
    from app.github import work_refs
    from app.github.checkout import replace_files
    try:
        target = stage.work(context) if stage.work else None
        if target is None:
            return False
        async with async_context(tempfile.TemporaryDirectory, dir=session_dir) as temporary:
            saved = Path(temporary) / 'saved'
            if not await work_refs.restore_work(
                    session_dir, session_dir.name, target.stage, saved, target.include,
                    prefix=target.prefix, token=_work_token, kind=work_refs.LATEST):
                return False
            await run_sync(replace_files, saved, project, target.include)
        return True
    except Exception as exc:
        logger.warning('The %s work of session %s was not restored: %s', stage.role,
                       session_dir.name, exc)
        return False


async def restore_stage_output(stage: StageSpec, session_dir: Path,
                               context: dict[str, Any]) -> bool:
    """Restore the stage's published output from the repository's work refs when it is
    missing on this worker, such as after a redeploy; true when it was restored."""
    from app.github import work_refs
    destination = session_dir / stage.artifact_subdir / stage.output_subdir
    try:
        target = stage.work(context) if stage.work else None
        if target is None or await run_sync(destination.exists):
            return False
        return await work_refs.restore_work(
            session_dir, session_dir.name, target.stage, destination, target.include,
            prefix=target.prefix, token=_work_token)
    except Exception as exc:
        logger.warning('The %s output of session %s was not restored: %s', stage.role,
                       session_dir.name, exc)
        return False


# The input entry that tells an agent about its own Docker daemon: `cache_ref`, the
# registry cache its builds read, through its proxy, or null without one.
DOCKER_KEY = 'docker'


async def docker_daemon(stage: StageSpec, context: dict[str, Any],
                        ) -> docker_agents.DockerDaemon | None:
    """The Docker daemon the stage's agent gets for `context`, if any, with the saved build
    cache registry when the context names a repository whose cache it keeps."""
    if not (config.AGENT_DOCKER_DAEMON and stage.docker_daemon
            and stage.docker_daemon(context)):
        return None
    try:
        registry = await build_cache.get_registry()
    except EndpointError as exc:
        # The agent still builds, without the cache.
        logger.warning('The build cache registry is unavailable: %s', exc.detail)
        registry = None
    repository = (context.get('repository') or {}).get('full_name')
    return docker_agents.DockerDaemon(registry=registry, repository=repository)


def docker_input(daemon: docker_agents.DockerDaemon) -> dict[str, Any]:
    return {'cache_ref': daemon.cache_ref() if daemon.cached else None}


async def run_stage(stage: StageSpec, session_id: str, context: dict[str, Any],
                    generated_code_dir: Path) -> dict[str, Any]:
    """The stage's published output, or `questions` the agent asked: then it is paused, and
    the same call with ANSWERS_KEY in the context continues it."""
    with trace_operation(f'build-{stage.role.replace("_", "-")}', session_id=session_id,
                         feature=stage.role.replace('_', '-'), input=context,
                         metadata=activity_metadata()) as span:
        result = await _run_stage(stage, session_id, context, generated_code_dir)
        if span is not None:
            span.update(output=result)
        return result


async def _run_stage(stage: StageSpec, session_id: str, context: dict[str, Any],
                     generated_code_dir: Path) -> dict[str, Any]:
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,200}', session_id):
        raise ApplicationError('Invalid session ID', non_retryable=True)
    answers = context.get(ANSWERS_KEY)
    resume = bool(context.get(RESUME_KEY))
    context = {key: value for key, value in context.items()
               if key not in (ANSWERS_KEY, RESUME_KEY)}
    if stage.owns is not None:
        context = for_author(context, stage.owns)
    logger.info('%s stage preparing inputs (session=%s)', stage.role, session_id)
    session_dir = generated_code_dir / session_id
    # A repair, or any run continuing the stage's published output, finds it again after
    # this worker lost it.
    await restore_stage_output(stage, session_dir, context)
    inputs = await run_sync(stage.prepare_inputs, session_dir, context,
                            embed_chars=(await get_agent_settings()).contract_embed_chars)
    daemon = await docker_daemon(stage, context)
    if daemon is not None:
        inputs = StageInputs(context={**inputs.context, DOCKER_KEY: docker_input(daemon)},
                             populate=inputs.populate)
    artifact_dir = session_dir / stage.artifact_subdir
    await run_sync(artifact_dir.mkdir, parents=True, exist_ok=True)
    paused = artifact_dir / docker_agents.PAUSED_DIR
    async with docker_agents.keep_activity_alive(stage.heartbeat):
        async with async_context(tempfile.TemporaryDirectory, dir=artifact_dir) as temporary:
            work = Path(temporary)
            workspace = work / 'workspace'
            if resume and not await run_sync(docker_agents.has_saved_run, paused):
                # The workspace the provider's limits or a worker restart stopped the agent
                # in was kept on another worker's disk, now lost, or never saved (its
                # worker was killed): a new run starts over, from the project as the
                # stage's latest work ref saved it when it stopped.
                logger.warning('%s stage lost the workspace its agent stopped in; starting '
                               'over from its saved work (session=%s)', stage.role, session_id)
                await run_sync(workspace.mkdir)
                await run_sync(inputs.populate, workspace)
                await run_sync(
                    (workspace / 'input.json').write_text,
                    json.dumps(inputs.context, ensure_ascii=False),
                )
                await restore_stage_project(stage, session_dir, context,
                                            workspace / stage.workspace_name)
            elif answers or resume:
                # The paused agent continues in the workspace it left, inputs included.
                await run_sync(docker_agents.resume_workspace, paused, workspace,
                               answers if answers else None)
            else:
                await run_sync(workspace.mkdir)
                await run_sync(inputs.populate, workspace)
                await run_sync(
                    (workspace / 'input.json').write_text,
                    json.dumps(inputs.context, ensure_ascii=False),
                )
            output = work / 'output'
            try:
                await docker_agents.run_agent(
                    stage.role, session_id, workspace, output, stage.workspace_name,
                    artifact_dir / 'agent.log', image_build=stage.image_build, paused=paused,
                    daemon=daemon,
                )
            except docker_agents.AgentPaused as exc:
                return paused_result(session_id, exc)
            except docker_agents.AgentLimited as exc:
                logger.warning('%s stage waits for its provider (session=%s): %s',
                               stage.role, session_id, exc.report.get('message'))
                await save_stage_work(stage, session_dir, context,
                                      paused / stage.workspace_name,
                                      'stopped by the provider\'s limits')
                return limited_result(session_id, exc)
            except docker_agents.AgentInterrupted as exc:
                # The worker shuts down: the stage's next attempt continues the kept
                # workspace, or, when there is none, starts over from this saved work.
                await save_stage_work(stage, session_dir, context,
                                      paused / stage.workspace_name if exc.kept else output,
                                      'stopped by a worker restart')
                raise
            except Exception as exc:
                await save_stage_work(stage, session_dir, context, output,
                                      f'agent failed: {_first_line(exc)}')
                raise
            try:
                return await _publish_output(stage, session_id, session_dir, context,
                                             artifact_dir, work, output, daemon)
            except Exception as exc:
                await save_stage_work(stage, session_dir, context, output,
                                      f'not published: {_first_line(exc)}')
                raise


# How much of an error the status of a stage's saved work keeps: enough for the tests
# or files an error names after its explanation.
STATUS_CHARS = 500


def _first_line(exc: BaseException) -> str:
    text = next((line.strip() for line in str(exc).splitlines() if line.strip()),
                type(exc).__name__)
    return text[:STATUS_CHARS]


async def _publish_output(stage: StageSpec, session_id: str, session_dir: Path,
                          context: dict[str, Any], artifact_dir: Path, work: Path,
                          output: Path, daemon: docker_agents.DockerDaemon | None = None,
                          ) -> dict[str, Any]:
    """Sanitize, validate, build and publish the agent's output. The output of an agent
    with a Docker daemon of its own writes its build cache, when it has one."""
    if stage.declined_result:
        declined = await run_sync(stage.declined_result, output)
        if declined is not None:
            logger.info('%s stage declined to publish an output (session=%s)',
                        stage.role, session_id)
            return {**declined, 'session_id': session_id}
    logger.info('%s stage sanitizing agent output (session=%s)', stage.role, session_id)
    clean = work / 'build'
    await run_sync(stage.sanitize_output, output, clean)
    await run_sync(stage.validate_output, clean)
    apply_corrections = (await run_sync(stage.input_corrections, output)
                         if stage.input_corrections else None)
    image = {}
    if stage.image_label:
        build_log = artifact_dir / 'image-build.log'
        logger.info('%s stage building %s image (session=%s, log=%s)',
                    stage.role, stage.image_label, session_id, build_log)
        image = {'image_id': await (
            stage.build_output(clean, build_log) if stage.build_output
            else build_image(clean, stage.image_label, build_log, cache=(
                (daemon.registry, daemon.repository)
                if daemon is not None and daemon.registry and daemon.repository else None)))}
    if apply_corrections is not None:
        # Only an output that is published corrects its inputs.
        await run_sync(apply_corrections)
    destination = artifact_dir / stage.output_subdir
    if await run_sync(destination.exists):
        await run_sync(shutil.rmtree, destination)
    await run_sync(os.replace, clean, destination)
    result = {**image, 'path': str(destination), 'session_id': session_id}
    await run_sync(publish_manifest, artifact_dir, result)
    logger.info('%s stage published its output (session=%s, image=%s, path=%s)',
                stage.role, session_id, image.get('image_id'), destination)
    await save_stage_work(stage, session_dir, context, destination, 'built',
                          published=True)
    return result
