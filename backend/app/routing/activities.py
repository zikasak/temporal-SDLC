"""Host-only routing of a change's criteria to the suite that can prove them."""
import dataclasses
import json
import logging
import os
import re
import shutil
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

from temporalio import activity
from temporalio.exceptions import ApplicationError

from app import docker_agents
from app.asyncio_utils import async_context, run_sync
from app.agent_workflows.contracts import on_demand_contracts, write_contracts
from app.settings.models import DEFAULT_CONTRACT_EMBED_CHARS
from app.settings.storage import get_agent_settings
from app.agent_workflows.host import (
    ANSWERS_KEY, RESUME_KEY, limited_result, copy_file, copy_regular_files, paused_result, delivery_language, write_language,
)
from app.config import GENERATED_CODE_DIR
from app.github.checkout import CHECKOUT_DIR, COMPONENTS_DIR
from app.implementation.activities import EXCLUDED
from app.languages import RUNTIME_FILE, TOOLS_DIR, BrowserSuite, Language
from app.languages.python.component_contract.make_stub import (
    UNSTUBBED_ADVICE, stub_collaborators, unstubbed)
from app.requirements.document import without_repeated_tables
from app.review.activities import record_baseline
from app.routing.agent import ROUTES
from app.surfaces import approvals as surface_approvals
from app.surfaces import registry
from app.surfaces.activities import read_descriptor
from app.surfaces.digest import digests as runner_digests
from app.api_design.openapi import render_openapi
from app.routing.browser import (
    OPERATIONS_FILE, PAGES_FILE, VIEWPORTS_FILE, absent_elements, check_page_conformance, check_page_routes,
    operations_list, read_document, read_page_contract,
)
from app.routing.components import (
    check_conformance, check_published, check_seams, read_components,
)
from app.routing.models import (
    ROUTES as ALL_ROUTES, ROUTING_ERROR, PageContractError, RoutingRejected, added_seams,
    read_routes,
)
from app.routing.parts import (
    PARTS_DIR, PARTS_KEY, SERVICE_PART, ComponentPart, component_parts,
)
from app.temporal.tracing import activity_metadata
from app.tracing import trace_operation

logger = logging.getLogger(__name__)

MAX_ROUTES_BYTES = 256 * 1024


@dataclasses.dataclass(frozen=True)
class OfferedSurfaces:
    """What the routing is offered of the repository's declared surfaces."""
    # The declared surfaces whose runner code is approved, as `name`, `kind` and
    # `description`: the only ones a `command` route may name (FR-341).
    surfaces: tuple[dict[str, str], ...] = ()
    # Whether the project has an HTTP API: a descriptor that declares surfaces and no
    # http one says it has none, so it has no `contract` route (FR-344). A repository
    # without a descriptor is judged as it always was.
    http: bool = True

    def names(self) -> tuple[str, ...]:
        return tuple(item['name'] for item in self.surfaces)


async def offered_surfaces(checkout: Path, context: dict[str, Any]) -> OfferedSurfaces:
    """The surfaces of the base branch's descriptor that routing is offered: a delivery's
    own runner files are never offered, and a surface whose current digest the administrator
    has not approved is hidden (FR-341, NFR-26)."""
    if not checkout.is_dir():
        return OfferedSurfaces()
    descriptor = await run_sync(read_descriptor, checkout)
    if not descriptor.surfaces:
        return OfferedSurfaces()
    repository = context.get('repository')
    full_name = repository.get('full_name') if isinstance(repository, dict) else None
    approved: set[str] = set()
    if full_name:
        found = await run_sync(runner_digests, checkout, descriptor)
        branch = str(repository.get('branch') or '')
        for surface in descriptor.surfaces:
            # Every declared surface's current digest is recorded as seen on the base
            # branch, so the administrator can approve it on the Settings page (FR-338).
            try:
                await surface_approvals.record_seen(
                    full_name=full_name, surface=surface.name, kind=surface.kind,
                    description=surface.description, digest=found[surface.name].digest,
                    source='base_branch', branch=branch, files=found[surface.name].files)
            except Exception:  # noqa: BLE001 - recording must not stop the routing
                logger.warning('The digest of surface %s could not be recorded', surface.name,
                               exc_info=True)
        try:
            approved = await surface_approvals.approved_surfaces(
                full_name, {name: item.digest for name, item in found.items()})
        except Exception:  # noqa: BLE001 - without the approvals nothing is offered
            logger.warning('The surface approvals could not be read; no surface is offered',
                           exc_info=True)
    command = registry.command.name
    return OfferedSurfaces(
        surfaces=tuple({'name': item.name, 'kind': item.kind, 'description': item.description}
                       for item in descriptor.surfaces
                       if item.name in approved and registry.get_kind(item.kind).name == command),
        http=descriptor.has_http)


def brief_ids(context: dict[str, Any]) -> list[str]:
    return [item['id'] for item in (context.get('brief') or {}).get('requirements', [])]


def _repository_file(language: Language, parts: list[ComponentPart], relative: Path) -> bool:
    """Whether the routing agent sees a file of the checkout: never Git data or the build
    output of the service or of another part."""
    if any(part.lower() in EXCLUDED | set(language.build_dirs) for part in relative.parts):
        return False
    for part in parts:
        if not part.is_service and relative.is_relative_to(part.root) and any(
                name.lower() in part.language.build_dirs
                for name in relative.relative_to(part.root).parts):
            return False
    return True


# Where the repository publishes its API contract, which the page contracts' fixtures are
# checked against when the delivery's context has no API design.
OPENAPI_PATH = Path('contracts/openapi.yaml')


def api_document(context: dict[str, Any], checkout: Path) -> dict[str, Any] | None:
    """The OpenAPI document of the API the delivery's client calls: rendered from the
    delivery's API design, or as the repository publishes it; None when there is neither."""
    api = context.get('api_design')
    if api:
        return read_document(render_openapi(api))
    published = checkout / OPENAPI_PATH
    if published.is_file() and not published.is_symlink():
        return read_document(published.read_text(encoding='utf-8'))
    return None


def describe_parts(parts: list[ComponentPart]) -> list[dict[str, Any]]:
    """What the routing agent is told of the repository's parts: each once, with
    `browser` when its web client has browser tests."""
    described: dict[str, dict[str, Any]] = {}
    for part in parts:
        if part.browser:
            described.setdefault(part.name, part.describe())['browser'] = True
        else:
            described[part.name] = {**part.describe(), **described.get(part.name, {})}
    return list(described.values())


def prepare_routing(language: Language, session_dir: Path, context: dict[str, Any],
                    workspace: Path, parts: list[ComponentPart], *,
                    embed_chars: int = DEFAULT_CONTRACT_EMBED_CHARS,
                    offered: OfferedSurfaces | None = None) -> None:
    """The repository as the delivery checked it out, without its Git data or build
    output, the contracts with the brief, and the published component contract of each
    part with its language's instructions and tools."""
    checkout = session_dir / CHECKOUT_DIR
    if not checkout.is_dir():
        raise ApplicationError('The repository checkout is unavailable', type=ROUTING_ERROR,
                               non_retryable=True)
    if not brief_ids(context):
        raise ApplicationError('The change has no requirements to route', type=ROUTING_ERROR,
                               non_retryable=True)
    copy_regular_files(checkout, workspace / 'routing' / 'repository',
                       include=lambda relative: _repository_file(language, parts, relative))
    contracts = without_repeated_tables(
        {key: value for key, value in context.items() if key not in ('language', 'repository')})
    index, files = on_demand_contracts(contracts, len(json.dumps(contracts)), embed_chars) or (contracts, {})
    others = [part for part in parts if not part.is_service]
    if others:
        index = {**index, 'parts': describe_parts(parts)}
    browsers = [part for part in others if part.browser_contract is not None]
    for part in browsers:
        browser = part.browser_contract
        assert browser is not None  # filtered above
        # The published page contract, which the agent extends rather than replaces.
        published = checkout / part.published_dir()
        if published.is_dir():
            copy_regular_files(published, workspace / 'routing' / part.contract_dir(),
                               include=lambda relative: True)
        for tool in browser.tools:
            (workspace / TOOLS_DIR).mkdir(exist_ok=True)
            copy_file(tool, workspace / TOOLS_DIR / tool.name)
    if browsers:
        try:
            document = api_document(context, checkout)
        except PageContractError as exc:
            # The repository's own contract: routing again cannot help until it changes.
            raise ApplicationError(str(exc), type=ROUTING_ERROR, non_retryable=True) from exc
        # How the check of the pages names the client's requests to the API.
        (workspace / TOOLS_DIR).mkdir(exist_ok=True)
        (workspace / TOOLS_DIR / OPERATIONS_FILE).write_text(
            json.dumps(operations_list(document) if document else []), encoding='utf-8')
    for part in parts:
        if part.contract is None:
            continue
        # The published component contract, which the agent extends rather than replaces.
        published = checkout / part.published_dir()
        if published.is_dir():
            copy_regular_files(published, workspace / 'routing' / part.contract_dir(),
                               include=lambda relative: True)
        for tool in part.contract.tools:
            (workspace / TOOLS_DIR).mkdir(exist_ok=True)
            copy_file(tool, workspace / TOOLS_DIR / tool.name)
    component = language.component_contract
    part_components = {part.language.name: contract.instructions.format(runtime=RUNTIME_FILE)
                       for part in others if (contract := part.contract) is not None}
    part_browser = {part.language.name: browser.instructions
                    for part in browsers if (browser := part.browser_contract) is not None}
    write_language(workspace, language, label=language.label, components=(
        component.instructions.format(runtime=RUNTIME_FILE) if component else ''),
        **({'part_components': part_components} if part_components else {}),
        **({'part_browser': part_browser} if part_browser else {}),
        **({'surfaces': list(offered.surfaces)} if offered and offered.surfaces else {}),
        **({'http': False} if offered and not offered.http else {}))
    if files:
        write_contracts(workspace, files)
    (workspace / 'input.json').write_text(json.dumps(index, ensure_ascii=False))


def read_output(output: Path, requirement_ids: list[str], language: Language,
                parts: list[ComponentPart],
                offered: OfferedSurfaces | None = None) -> dict[str, dict[str, Any]]:
    """The agent's output is untrusted: accept one bounded, complete routing, with the
    `component` route only at a seam of a part whose language has component contracts."""
    file = output / ROUTES
    if file.is_symlink() or not file.is_file() or file.stat().st_size > MAX_ROUTES_BYTES:
        raise RuntimeError('Routing did not produce routes')
    try:
        data = json.loads(file.read_text())
    except ValueError as exc:
        raise RuntimeError('The routes are not valid JSON') from exc
    others = tuple(part.name for part in parts if not part.is_service and not part.browser)
    browsers = tuple(part.name for part in parts if part.browser)
    components = bool(language.component_contract) or bool(others)
    offered = offered or OfferedSurfaces()
    # The routes of the registered surface kinds that this project offers, and the fallback
    # routes (FR-337): the route checks look kinds up, they compare no route literal.
    kinds = [kind.name for kind in registry.kinds()
             if {registry.component.name: components, registry.browser.name: bool(browsers),
                 registry.command.name: bool(offered.surfaces),
                 registry.http.name: offered.http}.get(kind.name, True)]
    allowed = tuple(route for route in ALL_ROUTES if route in registry.route_names(kinds))
    routes = read_routes(data, requirement_ids, allowed, others, browsers, offered.names())
    if language.component_contract is None:
        for requirement, route in routes.items():
            if (registry.kind_name_of(route['route']) == registry.component.name
                    and 'part' not in route['seam']):
                raise RuntimeError(f'Requirement {requirement} is routed to a seam of the '
                                   f'service, but {language.label} services have no component '
                                   'contracts')
    return routes


def _part_routes(part: ComponentPart, routes: dict[str, dict[str, Any]]) -> dict[str, Any]:
    if part.browser:
        return {requirement: route for requirement, route in routes.items()
                if registry.kind_name_of(route['route']) == registry.browser.name
                and route['page']['part'] == part.name}
    return {requirement: route for requirement, route in routes.items()
            if registry.kind_name_of(route['route']) == registry.component.name
            and route['seam'].get('part', SERVICE_PART) == part.name}


# How many of the repository's browser tests an error names.
NAMED_TESTS = 5


def repository_viewports(part: ComponentPart, checkout: Path) -> dict[str, list[str]]:
    """The viewports the repository's browser tests of a part are tagged with, each with
    the tests tagged with it."""
    suite = part.suite
    tests = checkout / part.tests_dir()
    if not isinstance(suite, BrowserSuite) or tests.is_symlink() or not tests.is_dir():
        return {}
    tagged: dict[str, list[str]] = {}
    for case in sorted(suite.test_cases(tests)):
        viewport = suite.viewport_of(case)
        if viewport is not None:
            tagged.setdefault(viewport, []).append(case)
    return tagged


def check_published_pages(part: ComponentPart, checkout: Path) -> None:
    """The repository's browser tests of a part are written against its published page
    contract: without it, a new one would not hold the viewports, pages and fixtures they
    use, and they could no longer be tracked or run. Raises PageContractError."""
    tagged = repository_viewports(part, checkout)
    published = checkout / part.published_dir()
    if tagged and not (published / PAGES_FILE).is_file():
        raise PageContractError(
            f'The repository has browser tests in {part.tests_dir()}/ but no published page '
            f'contract in {part.published_dir()}/ (an earlier delivery may have removed '
            'it): restore it from the repository\'s history, as it was when those tests were '
            'written')


def check_repository_viewports(part: ComponentPart, checkout: Path,
                               viewports: dict[str, Any]) -> None:
    """Every viewport the repository's browser tests of a part are tagged with is in its
    page contract: a test tagged with another runs in none and cannot be tracked. Raises
    PageContractError."""
    missing = {name: cases for name, cases in repository_viewports(part, checkout).items()
               if name not in viewports}
    if missing:
        named = [case for cases in missing.values() for case in cases][:NAMED_TESTS]
        raise PageContractError(
            f'The repository\'s browser tests in {part.tests_dir()}/ are tagged with '
            f'viewports {VIEWPORTS_FILE} does not have: {", ".join(sorted(missing))} '
            f'({"; ".join(named)}); restore them in '
            f'{part.published_dir()}/{VIEWPORTS_FILE}')


async def _publish_pages(part: ComponentPart, session_dir: Path, output: Path,
                         routes: dict[str, dict[str, Any]], repository: Path, work: Path,
                         artifact_dir: Path, document: dict[str, Any] | None) -> None:
    """Read and check a part's page contract, check it against the part's built client,
    with the elements the change adds expected absent, and keep it beside the routing,
    with the API's operations the runners name the page's requests by."""
    contract = part.browser_contract
    assert contract is not None  # only a part with browser tests is routed to a page
    # Without an API contract a page may call no operation, which the contract's checks
    # then say of any operation it names.
    document = document or {'paths': {}}
    clean = work / part.contract_dir()
    checkout = session_dir / CHECKOUT_DIR
    try:
        await run_sync(check_published_pages, part, checkout)
    except PageContractError as exc:
        # The repository's own: another run of the agent cannot restore it.
        raise RuntimeError(str(exc)) from exc
    try:
        read = await run_sync(read_page_contract, output / part.contract_dir(),
                              checkout / part.published_dir(), document, clean)
        check_page_routes(routes, read)
        await run_sync(check_repository_viewports, part, checkout, read['viewports'])
    except PageContractError as exc:
        raise RoutingRejected(str(exc)) from exc
    operations = operations_list(document)
    check = work / 'checks' / part.key
    await run_sync(check.mkdir, parents=True)
    log_dir = artifact_dir / PARTS_DIR / part.name / 'browser-logs'
    try:
        await check_page_conformance(contract, repository, part.root, clean, operations,
                                     absent_elements(routes), check, log_dir)
    except PageContractError as exc:
        # Elements the client shows that the routing says it lacks, or the reverse: only
        # the built client tells, which the agent cannot run.
        raise RoutingRejected(str(exc)) from exc
    target = artifact_dir / part.contract_dir()
    await run_sync(target.parent.mkdir, parents=True, exist_ok=True)
    await run_sync(shutil.move, clean, target)
    await run_sync(part.operations_file(session_dir).write_text, json.dumps(operations),
                   encoding='utf-8')


async def _publish_part(part: ComponentPart, session_dir: Path, output: Path,
                        routes: dict[str, dict[str, Any]], repository: Path, work: Path,
                        artifact_dir: Path) -> None:
    contract = part.contract
    assert contract is not None  # only a part with component tests is routed to
    clean = work / part.contract_dir()
    try:
        read = await run_sync(read_components, contract, output / part.contract_dir(),
                              repository, session_dir / CHECKOUT_DIR / part.published_dir(),
                              clean)
    except RuntimeError as exc:
        # The contract the agent wrote: another run, told why, can correct it.
        raise RoutingRejected(str(exc)) from exc
    if not part.is_service and read['runtime'].get('project') != part.root:
        raise RoutingRejected(f'Its {RUNTIME_FILE} names the project '
                           f'{read["runtime"].get("project")}, not the part\'s directory '
                           f'{part.root}')
    check_seams(routes, read['modules'])
    if part.is_service and part.language.name == 'python':
        seams: set[tuple[str, str]] = set()
        reasons: dict[tuple[str, str], str] = {}
        for route in routes.values():
            if registry.kind_name_of(route.get('route')) != registry.component.name:
                continue
            seam = route.get('seam') or {}
            module = seam.get('module')
            reason = str(route.get('reason') or '')
            for symbol in seam.get('symbols') or ():
                key = (module, symbol)
                seams.add(key)
                if reason:
                    reasons[key] = f'{reasons[key]}\n{reason}' if key in reasons else reason
        # The baseline holds no contracts/: the published stubs are the checkout's.
        published = session_dir / CHECKOUT_DIR / part.published_dir()
        source_root = read['runtime']['source_root']
        # Each collaborator the agent left out and no reason names is stubbed by the
        # host from the code, so a test can fake it; the stubs are then read as the
        # agent's are, and the contract is checked against the code with them.
        stubbed = await run_sync(stub_collaborators, repository, clean, source_root,
                                 seams=seams, reasons=reasons, published=published)
        if stubbed:
            logger.info('Stubbed the collaborators the routing left out (part=%s): %s',
                        part.name, stubbed)
            completed = work / f'{part.contract_dir()}-completed'
            try:
                read = await run_sync(read_components, contract, clean, repository,
                                      published, completed)
            except RuntimeError as exc:
                raise RoutingRejected(str(exc)) from exc
            await run_sync(shutil.rmtree, clean)
            await run_sync(shutil.move, completed, clean)
        missing = await run_sync(unstubbed, repository, clean, source_root, seams=seams,
                                 reasons=reasons, published=published)
        if missing:
            # The stubs and routes the agent wrote: another run, told why, can stub the
            # collaborators or name those that run as they are in the route's reason.
            raise RoutingRejected('\n'.join(missing) + '\n' + UNSTUBBED_ADVICE)
    added = added_seams(routes)
    if added:
        # Symbols the change adds first cannot match the code yet: the whole contract is
        # checked against the code once they are added, before anything runs through them.
        logger.info('The component contract of part %s names symbols the change adds; its '
                    'check waits for them (modules=%s)', part.name, sorted(added))
    else:
        log_dir = artifact_dir if part.is_service else artifact_dir / PARTS_DIR / part.name
        check = work / 'checks' / part.name
        await run_sync(check.mkdir, parents=True)
        await check_conformance(contract, repository, clean, list(read['modules']), check,
                                log_dir)
    target = artifact_dir / part.contract_dir()
    await run_sync(target.parent.mkdir, parents=True, exist_ok=True)
    await run_sync(shutil.move, clean, target)


async def publish_components(language: Language, session_dir: Path, output: Path,
                             routes: dict[str, dict[str, Any]], work: Path,
                             artifact_dir: Path, parts: list[ComponentPart],
                             document: dict[str, Any] | None = None) -> list[str]:
    """Validate the component contract the agent wrote for the `component` routes of each
    part, and the page contract for its `browser` routes, and check each against the
    code the delivery started from, then keep it beside the routing. `document` is the
    API's OpenAPI document, which the page contracts' fixtures are checked against.
    Returns the keys of the parts with routes (ComponentPart.key), in the order of
    `parts`."""
    # An earlier routing's contracts are never mistaken for this one's.
    for name in (COMPONENTS_DIR, PARTS_DIR):
        await run_sync(shutil.rmtree, artifact_dir / name, ignore_errors=True)
    routed = [(part, part_routes) for part in parts
              if (part_routes := _part_routes(part, routes))]
    if not routed:
        return []
    repository = await run_sync(record_baseline, language, session_dir)
    # Its own directory each time: a routing rejected and run again publishes into the
    # same `work`, where the last publishing left its checked contracts.
    work = work / f'publish-{uuid.uuid4().hex}'
    await run_sync(work.mkdir)
    for part, part_routes in routed:
        try:
            if part.browser:
                await _publish_pages(part, session_dir, output, part_routes, repository, work,
                                     artifact_dir, document)
            else:
                await _publish_part(part, session_dir, output, part_routes, repository, work,
                                    artifact_dir)
        except RuntimeError as exc:
            if part.is_service:
                raise
            what = 'page contract' if part.browser else 'component contract'
            error = RoutingRejected if isinstance(exc, RoutingRejected) else RuntimeError
            raise error(f'The {what} of part {part.name} is unusable: {exc}') from exc
    return [part.key for part, _ in routed]


async def check_published_contracts(language: Language, session_dir: Path,
                                    parts: list[ComponentPart], work: Path,
                                    artifact_dir: Path) -> None:
    """Check the component contract each part publishes against the code the delivery
    started from, before the agent extends it: the agent's own check, and the check of the
    contract it writes, cannot pass while a published stub no longer matches the code.
    Raises RuntimeError naming the part's published contract otherwise."""
    checkout = session_dir / CHECKOUT_DIR
    repository: Path | None = None
    for part in parts:
        contract = part.contract
        published = checkout / part.published_dir()
        if part.browser or contract is None or not published.is_dir():
            continue
        if repository is None:
            repository = await run_sync(record_baseline, language, session_dir)
        check = work / 'published-checks' / part.name
        await run_sync(check.mkdir, parents=True)
        log_dir = (artifact_dir if part.is_service
                   else artifact_dir / PARTS_DIR / part.name) / 'published'
        await check_published(contract, published, part.published_dir().as_posix(),
                              repository, check, log_dir)


# How many times the agent routes a change whose contract the host rejects for what it
# can correct (RoutingRejected), told why each time but the first.
ROUTING_ATTEMPTS = 3
# The time the routing's runs may take together, short of its activity's 100 minutes
# (agent_workflows.workflows) with room for the last check: a run is only started again
# when one as long as the last still fits, so a stage that times out never hides why.
ROUTING_SECONDS = 85 * 60
# The input entry that tells the agent why its last routing was rejected.
REJECTED_KEY = 'rejected'


def keep_routing(output: Path, routing: Path) -> None:
    """Put the routing a rejected run wrote (`output`) in the next run's `routing`, over
    the published contracts there, but for the repository, which `routing` holds
    afresh. Resolved first: a link above it (macOS's /var) is no link the agent made."""
    for source in sorted(output.resolve().iterdir()):
        if source.name == 'repository' or source.is_symlink():
            continue
        target = routing / source.name
        if source.is_dir():
            copy_regular_files(source, target, include=lambda relative: True)
        elif source.is_file():
            copy_file(source, target)


async def run_routing(session_id: str, context: dict[str, Any]) -> dict[str, Any]:
    """The routes, or `questions` the agent asked: then it is paused, and the same call
    with ANSWERS_KEY in the context continues it."""
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,200}', session_id):
        raise ApplicationError('Invalid session ID', non_retryable=True)
    answers = context.get(ANSWERS_KEY)
    # An agent its provider's limits stopped continues where it was, as a paused one does.
    resume = bool(context.get(RESUME_KEY))
    context = {key: value for key, value in context.items()
               if key not in (ANSWERS_KEY, RESUME_KEY)}
    language = delivery_language(context.get('language'))
    session_dir = GENERATED_CODE_DIR / session_id
    artifact_dir = session_dir / 'routing'
    checkout = session_dir / CHECKOUT_DIR
    parts = (await run_sync(component_parts, language, checkout) if checkout.is_dir()
             else [ComponentPart(SERVICE_PART, '.', language)])
    paused = artifact_dir / docker_agents.PAUSED_DIR
    # The surfaces the routing is offered: the base branch's descriptor and the approved ones.
    offered = await offered_surfaces(checkout, context)
    async with async_context(tempfile.TemporaryDirectory) as temporary:
        work = Path(temporary)
        workspace = work / 'workspace'
        await run_sync(artifact_dir.mkdir, parents=True, exist_ok=True)
        # A continued run that did not save where it was (its worker was killed) starts
        # over.
        if (answers or resume) and (
                not resume or await run_sync(docker_agents.has_saved_run, paused)):
            await run_sync(docker_agents.resume_workspace, paused, workspace,
                           answers or None)
        else:
            await run_sync(workspace.mkdir)
            await run_sync(prepare_routing, language, session_dir, context, workspace,
                           parts, embed_chars=(await get_agent_settings()).contract_embed_chars,
                           offered=offered)
            try:
                async with docker_agents.keep_activity_alive(
                        'Checking the published component contract'):
                    await check_published_contracts(language, session_dir, parts, work,
                                                    artifact_dir)
            except RuntimeError as exc:
                # The repository's own contract: routing again cannot help until it changes.
                raise ApplicationError(str(exc), type=ROUTING_ERROR,
                                       non_retryable=True) from exc
        started = time.monotonic()
        for attempt in range(1, ROUTING_ATTEMPTS + 1):
            run_started = time.monotonic()
            async with docker_agents.keep_activity_alive('Routing the acceptance criteria'):
                output = work / f'output-{attempt}'
                try:
                    await docker_agents.run_agent(
                        'routing', session_id, workspace, output, 'routing',
                        artifact_dir / ('agent.log' if attempt == 1
                                        else f'agent-{attempt}.log'), paused=paused,
                        image_build=dataclasses.replace(
                            docker_agents.default_agent_image('routing', 'routing'),
                            dockerfile=language.agent_dockerfile))
                except docker_agents.AgentPaused as exc:
                    return paused_result(session_id, exc)
                except docker_agents.AgentLimited as exc:
                    return limited_result(session_id, exc)
                except docker_agents.AgentCredentialsError as exc:
                    # Routing again cannot help until the settings or the worker change.
                    raise ApplicationError(str(exc), type=ROUTING_ERROR,
                                           non_retryable=True) from exc
            try:
                routes = await run_sync(read_output, output, brief_ids(context), language,
                                        parts, offered)
                document = (await run_sync(api_document, context, checkout)
                            if any(part.browser for part in parts) else None)
                async with docker_agents.keep_activity_alive('Checking the component contract'):
                    routed = await publish_components(language, session_dir, output, routes,
                                                      work, artifact_dir, parts, document)
                break
            except RoutingRejected as exc:
                now = time.monotonic()
                if (attempt == ROUTING_ATTEMPTS
                        or now - started + (now - run_started) > ROUTING_SECONDS):
                    raise ApplicationError(str(exc), type=ROUTING_ERROR,
                                           non_retryable=True) from exc
                # Only the host can build the client the contract is checked against: the
                # agent is run again, told why, from the routing it wrote.
                logger.info('Routing rejected, routing again (session=%s, attempt=%s): %s',
                            session_id, attempt, exc)
                workspace = work / f'workspace-{attempt + 1}'
                await run_sync(workspace.mkdir)
                await run_sync(prepare_routing, language, session_dir,
                               {**context, REJECTED_KEY: str(exc)}, workspace, parts,
                               embed_chars=(await get_agent_settings()).contract_embed_chars,
                               offered=offered)
                await run_sync(keep_routing, output, workspace / 'routing')
            except RuntimeError as exc:
                # The same routing fails the same way again: the user is told why.
                raise ApplicationError(str(exc), type=ROUTING_ERROR,
                                       non_retryable=True) from exc
    components = artifact_dir / COMPONENTS_DIR
    # The parts with routes, which the stages after the routing read from this file.
    result = {'session_id': session_id, 'routes': routes, 'path': str(artifact_dir),
              PARTS_KEY: [part.record() for part in parts if part.key in routed],
              # The surfaces the routing was offered, which the verification runs the
              # routed ones of.
              **({'surfaces': list(offered.surfaces)} if offered.surfaces else {}),
              # Every part beside the service the routing could route to, routed or not.
              **({'repository_parts': others} if (others := sorted(
                  {part.name for part in parts if not part.is_service})) else {}),
              **({'components': str(components)} if SERVICE_PART in routed else {})}
    manifest = artifact_dir / f'{uuid.uuid4().hex}.json'
    await run_sync(
        manifest.write_text, json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    await run_sync(os.replace, manifest, artifact_dir / ROUTES)
    logger.info('Routing finished (session=%s, routes=%s)', session_id,
                {key: value['route'] for key, value in routes.items()})
    return result


@activity.defn
async def route_requirements(session_id: str, context: dict[str, Any]) -> dict[str, Any]:
    with trace_operation('route-requirements', session_id=session_id, feature='routing',
                         input=context.get('brief'), metadata=activity_metadata()) as span:
        result = await run_routing(session_id, context)
        if span is not None:
            span.update(output=result)
        return result
