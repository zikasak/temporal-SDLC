"""What the delivery pipeline is asked to build and how far it has come."""
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, ClassVar, Literal, NotRequired, TypedDict

from app.api_design.models import ApiModel
from app.config import PULL_REQUEST_CHECK_INTERVAL_SECONDS
from app.delivery.rounds import RoundOutcome
from app.diagnosis.models import RepairRound
from app.github.models import (
    PublicationStatus, PullRequest, PullRequestMention, RepositoryCheckout,
    RepositoryPublication, RepositorySelection,
)
from app.llm.questions import Question
from app.requirements.models import MaintenanceConcerns, Requirement, TaskKind
from app.review.models import FindingsAcceptance, ReviewRound
from app.routing.models import RequirementRoute, RoutingStatus
from app.verification.models import TestFailure, VerificationResult, VerificationStatus

# `review` runs a failed code review again on the verified delivery, or goes on from a
# correction of review findings that did not pass verification.
# `unit_tests` starts the repository's own unit tests' author, and the verification after
# it, over.
RetryStage = Literal['server', 'tests', 'unit_tests', 'documentation', 'repository', 'review']
RETRY_STAGES = ('server', 'tests', 'unit_tests', 'documentation', 'repository', 'review')
NAMED_TESTS = 5
# How many answered rounds of agent questions a delivery keeps for its later agents.
MAX_AGENT_ANSWERS = 20
# How long a finished delivery waits for the user's next decision, such as a retry, and
# its sessions with it. Only a closed workflow falls to the namespace's retention.
TASK_IDLE_TIMEOUT = timedelta(days=14)
# How often a delivery that waits after its push checks the state of its pull request
# (the `pull_request_state` activity): the configured interval, one hour unless the
# instance configures another (PULL_REQUEST_CHECK_INTERVAL_SECONDS).
PULL_REQUEST_CHECK_INTERVAL = timedelta(seconds=PULL_REQUEST_CHECK_INTERVAL_SECONDS)
# How often a delivery that waits after its push asks GitHub for the checks of the pushed
# commit while they run, how long it waits for the first check to appear before it takes
# the repository to have no CI, and how long it waits for them all to finish.
CI_CHECK_INTERVAL = timedelta(minutes=2)
CI_REGISTRATION_GRACE = timedelta(minutes=10)
CI_CHECK_TIMEOUT = timedelta(hours=3)
# How many fix rounds in a row a delivery starts on its own for failed CI checks, before
# it only reports them; a push that passes CI, or one the user asked for, starts the
# count over. Within the ceiling each round has to be earned by progress
# (app.delivery.rounds); runs that began before that keep the old, fixed limit.
MAX_CI_FIX_ROUNDS = 6
LEGACY_CI_FIX_ROUNDS = 2
# `pending` while the pushed commit's checks run or none has appeared yet; `passed` when
# they all succeeded or were skipped; `failed` when one failed or timed out;
# `inconclusive` when they finished otherwise, such as cancelled; `none` when no check
# appeared within CI_REGISTRATION_GRACE; `timed_out` when they ran longer than
# CI_CHECK_TIMEOUT; `unavailable` when the GitHub App may not read them.
CiStatus = Literal['pending', 'passed', 'failed', 'inconclusive', 'none', 'timed_out',
                   'unavailable']
# How a delivery rejects a mention it already has; handing a mention over is idempotent.
MENTION_HANDLED = 'This comment was already handled.'
# How a delivery whose pull request was just merged or closed rejects a mention: it is
# handed over again once the delivery has closed.
DELIVERY_CLOSING = 'The delivery is closing: its pull request was merged or closed.'
# How the tests a change added fared against the service as the repository holds it.
# `reproduced`: they all fail and the existing tests pass, so the change has something to
# turn green. `not_reproduced`: one of them does not fail, so nothing may be fixed.
# `prepared`: the code has the seam the change adds before it reproduces anything, and
# conforms to the component contract with it.
SeamStatus = Literal['not_applicable', 'waiting', 'running', 'prepared', 'error']
BaselineStatus = Literal['not_applicable', 'waiting', 'running', 'reproduced', 'not_reproduced',
                         'skipped', 'error']


# How the session IDs of flows that carry on a closed delivery begin.
FOLLOW_UP_PREFIX = 'fix-session-'


def delivery_id(session_id: str) -> str:
    """The workflow that delivers a session's task; manual retries are new runs of it."""
    return f'delivery-{session_id}'


class CiCheck(TypedDict):
    """One check of a pushed commit, such as a GitHub Actions job."""

    name: str
    # queued, in_progress or completed, as GitHub reports it.
    status: str
    # success, failure, timed_out, cancelled, skipped, neutral... once completed.
    conclusion: str | None
    url: str | None


class CiChecks(TypedDict):
    """The repository's CI on the pull request's current head commit while the delivery
    waits after its push: the GitHub checks of the commit, which run what verification
    does not, such as the repository's own unit tests. The delivery's own pushed commit
    until someone else pushes to the pull request branch, then that newer head commit."""

    commit: str
    status: CiStatus
    # When the delivery first saw this head commit (ISO 8601), what the grace period and
    # the timeout count from; reset each time the head commit changes.
    since: str
    checks: list[CiCheck]
    # Why the checks could not be read, while `unavailable`.
    error: str | None
    # The automatic fix round that pushed the commit, 0 for any other push.
    fix_round: int
    # Whether someone other than the delivery pushed the commit: its CI is then only
    # reported, with no automatic fix round and no pull request comment. Missing from
    # states recorded before it was, which with_ci_defaults fills in.
    pushed_outside: NotRequired[bool]


def with_ci_defaults(progress: 'DeliveryProgress') -> 'DeliveryProgress':
    """The progress with the fields its CI lacks when it was recorded before they were."""
    if progress.ci is not None and 'pushed_outside' not in progress.ci:
        progress.ci['pushed_outside'] = False
    return progress


class Brief(TypedDict):
    """What a change to an existing service asks for, as its interview recorded it: the
    problem, the expected behaviour and the acceptance criteria."""

    requirements: list[Requirement]
    requirements_document: str
    # Requirements of the repository's contract that the change ends.
    retired: list[Requirement]
    # What a maintenance task concerns: its code, its own tests or both.
    concerns: NotRequired[MaintenanceConcerns]


class AgentQuestions(TypedDict):
    """Questions a coding agent asked with ask_user. Its run is paused until they are
    answered, and only it ever sees the answers."""

    # The stage workflow that waits for the answers; they are sent to it.
    workflow_id: str
    # Which agent asked: implementation, tests, documentation or diagnosis.
    stage: str
    questions: list[Question]


class AnsweredQuestions(TypedDict):
    """Questions a coding agent asked with ask_user, with the user's answers: decisions
    of the user's about the task that its later agents, the review included, hold to
    beside the requirements."""

    # Which agent asked: implementation, tests, documentation or diagnosis.
    stage: str
    questions: list[Question]
    answers: list[str]


class ProviderWait(TypedDict):
    """A coding agent stopped by its model provider's limits (rate, quota or usage): its
    stage waits, then continues it where it stopped."""

    workflow_id: str
    stage: str
    # When it goes on (ISO 8601), and what the provider said, without credentials.
    until: str
    message: str | None


@dataclass
class TaskSpec:
    """The task one delivery builds, as the session that specified it left it."""

    # Names the artifacts, the repository checkout and the published branch.
    session_id: str
    # The contract: the session's own, or for a change to an existing service the one
    # its repository was published with.
    requirements: list[Requirement]
    requirements_document: str
    api: ApiModel
    # The stored OpenAPI document the server code is generated from; a change that
    # leaves the API as it is generates none.
    document_id: str | None = None
    # What the user said the task is. A bugfix changes the repository's service for its
    # brief, a maintenance task the repository without changing what its service does, and
    # a documentation task its documentation; every other kind is built as a new service.
    kind: TaskKind | None = None
    brief: Brief | None = None
    # Missing when the session expired before a language was chosen.
    language: str | None = None
    repository: RepositorySelection | None = None
    checkout: RepositoryCheckout | None = None
    # An onboarding of the repository's existing code: no code is generated, the contract
    # tests and a root Dockerfile are written and verified against that code, which
    # changes only where the user confirmed a bug in it.
    onboarding: bool = False
    # The task's architecture, as Markdown and in machine-readable form: given to the
    # coding agents and committed with the contract as contracts/architecture.md and
    # contracts/architecture.json. None for a task specified before architectures were.
    architecture: str | None = None
    architecture_structure: dict[str, Any] | None = None
    # An onboarding that adds only the architecture to the repository's contract: nothing
    # is written, verified or reviewed, the two files are pushed with a pull request.
    architecture_only: bool = False
    # What a task that is not an onboarding with surfaces has: see SurfaceTaskSpec.
    http_surface: ClassVar[bool | None] = None
    surface_files: ClassVar[dict[str, str] | None] = None


@dataclass
class SurfaceTaskSpec(TaskSpec):
    """A task spec that also carries an onboarding's surfaces. TaskSpec's own parameters
    stay as the published component contract declares them."""

    # Whether the project serves HTTP (False: no api.json, openapi.yaml, HTTP contract
    # tests or root Dockerfile, and verification runs through the drafted surfaces; None
    # for an onboarding that did not detect any), and the drafted surface files by
    # repository path that passed their smoke test.
    http_surface: bool | None = None
    surface_files: dict[str, str] | None = None


def maintenance_concerns(spec: TaskSpec) -> MaintenanceConcerns | None:
    """What a maintenance task concerns, as its interview recorded it; None for any other
    kind. The code's author runs for `code` and `both`, the unit tests' author for `tests`
    and `both`."""
    if spec.kind != 'maintenance':
        return None
    return (spec.brief or {}).get('concerns') or 'code'


@dataclass
class DeliveryProgress:
    """Each stage's result or error, as the session API reports them."""

    # Where CodegenWorkflow wrote the generated code, once it has run.
    code: dict[str, Any] | None = None
    code_error: str | None = None
    implementation: dict[str, Any] | None = None
    implementation_error: str | None = None
    tests: dict[str, Any] | None = None
    tests_error: str | None = None
    # The repository's own unit tests as their author, on the test side, last changed
    # them: the stage result, with the files it `changed`. None while it has not run: it
    # runs for a maintenance task about the tests and when the checks fail on a test.
    unit_tests: dict[str, Any] | None = None
    unit_tests_error: str | None = None
    # The component tests of a change's criteria routed to a seam of the code, written
    # beside its contract tests: the stage result, with `added_tests`.
    component_tests: dict[str, Any] | None = None
    component_tests_error: str | None = None
    # What the author of a documentation task wrote: the only stage such a task has.
    documentation: dict[str, Any] | None = None
    documentation_error: str | None = None
    # Which suite can prove each acceptance criterion of a bugfix, by requirement ID,
    # decided before any test is written. A criterion no suite can observe stops the
    # delivery there, with routing_error saying which and why.
    routing: dict[str, RequirementRoute] | None = None
    routing_error: str | None = None
    routing_status: RoutingStatus = 'not_applicable'
    # The seam a change adds first, with no behaviour change, when a criterion routed to
    # the component tests is observed at symbols the code does not have yet: the stage
    # result, whose `path` and `image_id` are the code with the seam. The baseline runs
    # against it, which proves the seam changed nothing the existing tests check, and the
    # fix starts from it.
    seam: dict[str, Any] | None = None
    seam_error: str | None = None
    seam_status: SeamStatus = 'not_applicable'
    # The review rounds of the seam before any test is written, each followed by its
    # author's correction of their findings, while the seam is `running`.
    seam_reviews: list[ReviewRound] = field(default_factory=list)
    # The run of a change's tests against the service as the repository holds it.
    baseline: VerificationResult | None = None
    baseline_error: str | None = None
    baseline_status: BaselineStatus = 'not_applicable'
    # The run of the new tests of the declared surfaces a change's criteria were routed to,
    # against the repository as it holds it (the delivery's code left out).
    surface_baseline: ClassVar[dict[str, Any] | None] = None
    # The stage result of each such surface's test author, by the surface's name, with the
    # files of its tests_dir it `changed`.
    surface_tests: ClassVar[dict[str, Any] | None] = None
    # The review rounds of a change's regression tests once the baseline was reproduced,
    # before the fix: each followed by the authors' correction of their findings and the
    # baseline again.
    test_reviews: list[ReviewRound] = field(default_factory=list)
    # The component tests' runs beside the contract tests': against the code as the
    # repository holds it, judged with `baseline` into `baseline_status`, and against the
    # changed code, which verification runs once the change conforms to its component
    # contract.
    component_baseline: VerificationResult | None = None
    component_verification: VerificationResult | None = None
    verification: VerificationResult | None = None
    verification_error: str | None = None
    verification_status: VerificationStatus = 'not_applicable'
    # The run of the repository's tests an API change rewrote or removed, as they were,
    # against the changed service.
    existing_tests: VerificationResult | None = None
    # One entry per diagnosed verification failure: which side was sent back for repair.
    repairs: list[RepairRound] = field(default_factory=list)
    # The new branch holding the sources that passed verification, or documentation
    # that no check exists for yet, which the publication then says.
    publication: RepositoryPublication | None = None
    publication_error: str | None = None
    publication_status: PublicationStatus = 'not_applicable'
    # Open questions of the coding agents, which wait for their answers.
    agent_questions: list[AgentQuestions] = field(default_factory=list)
    # Agents waiting for their model provider's limits, which go on by themselves.
    provider_waits: list[ProviderWait] = field(default_factory=list)
    # The last run of the repository's checks script over the delivered repository
    # (app.verification.checks): its status, the excerpt of a failed run's output and the
    # LLM's `analysis` of it; None while it has not run.
    checks: dict[str, Any] | None = None
    # Why automatic repair rounds stopped (app.delivery.rounds), and whether they would
    # have gone on; None while none was decided.
    repair_decision: dict[str, Any] | None = None
    # Every code review round of the delivery, oldest first.
    reviews: list[ReviewRound] = field(default_factory=list)
    # Why the last code review failed to run; cleared when a review completes.
    review_error: str | None = None
    # The branch digests of the surfaces whose runner code this delivery changed, as the
    # SurfaceApproval entries of the API: pending while the delivery waits for the
    # administrator's decision, approved once verification may run them, rejected when a
    # rejection ended the delivery. Empty when it changed no runner code.
    runner_approvals: ClassVar[Sequence[dict[str, Any]]] = ()
    # Raised when the correction of a review round's findings did not pass verification;
    # retrying the review goes on from that correction.
    correction_failed: bool = False
    # Raised when findings remained after the last review round and the delivery was
    # pushed as unverified; the user accepts it or gives instructions.
    open_findings: bool = False
    findings_acceptance: FindingsAcceptance | None = None
    # The pull request step after the push, with the values of publication_status. Its
    # error never fails the push or the delivery; retrying the repository stage pushes
    # again and retries it. The pull request stays when updating it fails.
    pull_request: PullRequest | None = None
    pull_request_error: str | None = None
    pull_request_status: PublicationStatus = 'not_applicable'
    # Why the LLM could not write the pull request's title and description at the last
    # open or update, so the generic text was used. Never an error of the step; retrying
    # the repository stage has the LLM write them again. Cleared once LLM text is used.
    pull_request_text_error: str | None = None
    # The authorised mentions of the app on the pull request that the delivery still works
    # on, without their text; every mention, with its text, is in the mention history
    # (app.delivery.mentions), and the progress the session API reports shows them all.
    mentions: list[PullRequestMention] = field(default_factory=list)
    # Whether an onboarding changed the repository's existing code, which it does only
    # after the user confirmed a bug in it; the commit and pull request then say so.
    existing_code_changed: bool = False
    # The repository's CI on the last pushed commit, watched while the delivery waits.
    ci: CiChecks | None = None
    # The new top-level flows that fix rounds started after this delivery's flow closed,
    # oldest first; reported by the session API, not kept by the workflow.
    fix_flow_ids: list[str] = field(default_factory=list)


@dataclass
class FlowProgress(DeliveryProgress):
    """The progress of a delivery whose changes the declared surfaces test: DeliveryProgress
    with the surfaces' stage results. DeliveryProgress's own parameters stay as the
    published component contract declares them."""

    surface_baseline: dict[str, Any] | None = None
    surface_tests: dict[str, Any] | None = None
    runner_approvals: list[dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True)
class SuiteRun:
    """One suite's run of a change: what it is called, what it ran, the tests the change
    added to it and the repository's tests a repair corrected in it."""
    name: str
    result: VerificationResult
    added: list[str]
    changed: list[str] = field(default_factory=list)
    # What a criterion its tests skip on should be rephrased as.
    observable: str = "behaviour the service's HTTP API shows"


def contract_run(result: VerificationResult, added: list[str],
                 changed: list[str]) -> SuiteRun:
    return SuiteRun('contract tests', result, added, changed)


def component_run(result: VerificationResult, added: list[str],
                  changed: list[str] | None = None) -> SuiteRun:
    return SuiteRun('component tests', result, added, changed or [],
                    observable='behaviour a seam of the code shows')


# What the baseline runs against: the repository's code, or that code with the seam the
# change added first.
REPOSITORY_CODE = 'the service as the repository holds it'
SEAM_CODE = 'the code with only the seam the change added'


def judge_baseline(result: VerificationResult | None, added: list[str], changed: list[str],
                   component: SuiteRun | None = None,
                   seam: bool = False) -> tuple[BaselineStatus, str | None]:
    """What a baseline run proves, and what to tell the user when it proves too little.

    `added` are the tests the change added. `changed` are repository tests a repair
    corrected because the change made them wrong; those may fail or pass here. A change
    with component tests is judged on both suites' runs: `component`, and `result`, which
    is None when it has no contract tests to run at all. `seam` is true when the runs were
    against the code with the seam the change added first, which has to change nothing
    the existing tests check. A run whose tests the runner stopped at its time limit
    proves nothing either."""
    runs = [*([contract_run(result, added, changed)] if result is not None else []),
            *([component] if component else [])]
    code = SEAM_CODE if seam else REPOSITORY_CODE
    for run in runs:
        error = _baseline_error(run, prefix=bool(component), code=code)
        if error:
            return 'error', error
    for run in runs:
        error = _hung_tests(run, prefix=bool(component))
        if error:
            return 'error', error
    added_all = [(run, case) for run in runs for case in run.added]
    passing = []
    for run, case in added_all:
        tracked = run.result['tracked']
        assert tracked is not None  # _baseline_error returned no error, so it ran
        if tracked[case]['failed'] < tracked[case]['tests']:
            passing.append(case)
    if passing or not added_all:
        return 'not_reproduced', (
            (f'Added tests that do not fail against {code}: '
             f'{", ".join(passing[:NAMED_TESTS])} ({len(passing)} of {len(added_all)}).'
             if passing else 'No added test is left in the suite.')
            + ' The problem was not reproduced, so nothing was changed.'
            + (' Either the problem is not where the brief puts it, or adding the seam '
               'already changed what the tests observe; retrying the tests adds the seam '
               'again.' if seam and passing else ''))
    return 'reproduced', None


SURFACE_REPRODUCE_INSTRUCTIONS = (
    'These tests of the surface were run against the code as the repository holds it, before '
    'the fix, and every one of them passed or none of them failed. A regression test has to '
    'fail without the fix: rewrite the tests so that they fail for exactly the behaviour the '
    'acceptance criteria describe, and pass once it is fixed.')


def surface_reproduce_request(attempt: int) -> dict[str, Any]:
    """What the author of a surface's tests receives to correct tests the baseline run
    showed written wrong: they passed without the fix."""
    return {'attempt': attempt, 'reproduce': True,
            'instructions': SURFACE_REPRODUCE_INSTRUCTIONS, 'test_failures': [],
            'failing_tests': 0}


def _surface_passing_tests(record: dict[str, Any],
                           files: list[str] | None) -> list[str] | None:
    """The new tests of one surface that did not fail in its baseline run: the report's
    cases whose file is one the surface's author added or changed (TR-33: identity comes
    from the report). None when the report cannot tell the new tests apart: it names no
    file, or no case's file is one of the author's."""
    cases = record.get('cases')
    if not files or not cases:
        return None
    wanted = {path.strip('/') for path in files}
    new = [case for case in cases
           if case.get('file') and case['file'].lstrip('./').strip('/') in wanted]
    if not new:
        return None
    return [case['identity'] for case in new if case['outcome'] not in ('failed', 'error')]


def judge_surface_baseline(result: dict[str, Any] | None, names: list[str],
                           changed: dict[str, list[str]] | None = None,
                           ) -> tuple[BaselineStatus, str | None, list[str]]:
    """What the run of the surfaces' new tests against the repository as it is proves: that
    every new test of every surface fails there (`reproduced`), or why not. The new tests
    are the report's cases from the files the surface's author added or changed
    (`changed`, by surface); when a report names no such file, the surface counts as
    reproduced when its run failed at all. The surfaces with new tests that passed are
    returned third, their tests named in the message: their authors rewrite them."""
    records = {item['surface']: item for item in (result or {}).get('surfaces') or []}
    errors = [f'{name}: {records.get(name, {}).get("error") or "no result"}' for name in names
              if name not in records or records[name].get('status') == 'error'
              or records[name].get('error')]
    if result is None or errors or result.get('status') == 'error':
        return 'error', ('The new tests of the surfaces could not be run against the code as '
                         'the repository holds it'
                         + (f' ({"; ".join(errors)[:600]}).' if errors else '.')), []
    passing: list[str] = []
    named: list[str] = []
    for name in names:
        new_passing = _surface_passing_tests(records[name], (changed or {}).get(name))
        if new_passing is None:
            # The report cannot say which tests are new: the run has to have failed.
            if records[name].get('status') != 'failed':
                passing.append(name)
        elif new_passing:
            passing.append(name)
            named += [f'{name}: {test}' for test in new_passing]
    if passing:
        which = (f'The new tests that do not fail: {", ".join(named[:NAMED_TESTS])} '
                 f'({len(named)}). ' if named else '')
        return 'not_reproduced', (
            f'The tests of the surfaces {", ".join(passing)} do not fail against the code as '
            f'the repository holds it. {which}The problem was not reproduced, so nothing was '
            'changed.'), passing
    return 'reproduced', None, []


def _baseline_error(run: SuiteRun, prefix: bool, code: str = REPOSITORY_CODE) -> str | None:
    """Why one suite's baseline run proves nothing. `prefix` names the suite, for a change
    that has two, and `code` what the run was against."""
    result, tracked = run.result, run.result['tracked']
    named = f'{run.name[0].upper()}{run.name[1:]}: ' if prefix else ''
    if result['status'] == 'error' or tracked is None:
        reason = (result.get('error') or '').strip().rstrip('.')
        return f'{named}The baseline run could not complete' + (
            f': {reason}.' if reason else '.')
    if result['skipped']:
        # However it came to be skipped, a test that does not run protects nothing. A
        # regression test that skips itself was written for a criterion its suite cannot
        # observe: the routing sent it to the wrong suite, and a new test fares no better.
        return (f'{named}Tests skipped themselves in the baseline run: {result["skipped"]}'
                f'{named_skips(result)}. A test that skips itself was written for '
                f'a criterion the {run.name} cannot observe, so the routing of '
                'that criterion to them was wrong and the baseline proves nothing. '
                f'Rephrase the criterion as {run.observable}, '
                'in a fork of the interview, or write the regression tests again if '
                'the skip has another cause.')
    missing = result['missing_tests']
    if missing:
        return (f'{named}Tests of the suite that did not run in the baseline run: '
                f'{", ".join(missing[:NAMED_TESTS])} ({len(missing)}). Every test '
                'of the suite has to run for the baseline to prove anything.')
    existing = result['failures'] + result['errors'] - sum(
        tracked[case]['failed'] for case in {*run.added, *run.changed})
    if existing:
        return (f'{named}Existing tests failing against {code}: {existing}. The added tests '
                'prove nothing until the existing suite passes there.'
                + (' Adding the seam was to change nothing they check; retrying the tests '
                   'adds it again.' if code == SEAM_CODE else ''))
    return None


# How the Python runner's per-test limit (pytest-timeout, in its Dockerfile) reports a
# test it stopped.
RUNNER_TIMEOUT = re.compile(r'\s*Failed: Timeout >\d')


def hung_tests(result: VerificationResult | None) -> list[TestFailure]:
    """The tests of a run that the runner stopped at its per-test time limit."""
    return [item for item in (result or {}).get('test_failures') or []
            if RUNNER_TIMEOUT.match(item['message'])]


# What the author of a suite whose tests hung in the baseline run is asked to do.
BOUND_INSTRUCTIONS = (
    'The runner stopped the tests in `broken_tests` at its per-test time limit when they ran '
    'against the code without the change: each one waited, with no bound of its own, for '
    'something that code never does. Rewrite only those tests so that every wait for what '
    'the change is to do gives up after a few seconds and fails with an assertion that says '
    'what did not happen, while what each test asserts stays the same. Fakes of '
    'collaborators answer at once and never wait for something the test may not provide.')


def bound_request(hung: list[TestFailure], attempt: int) -> dict[str, Any]:
    """What the author of a suite receives to bound the waits of its `hung` tests: a
    repair that may change those tests alone."""
    return {'attempt': attempt, 'bound': True, 'instructions': BOUND_INSTRUCTIONS,
            'test_failures': hung[:NAMED_TESTS * 6], 'failing_tests': len(hung),
            'broken_tests': [{'class_name': item['class_name'], 'name': item['name']}
                             for item in hung]}


def unreproducing_tests(result: VerificationResult, added: list[str],
                        changed: list[str] | None = None) -> dict[str, list[str]] | None:
    """The tests a change `added` to a suite that its baseline run shows were written
    wrong, and that their author can correct alone, by what is wrong with them:
    `passing`, those that did not fail against the code without the change, so they do
    not reproduce the problem, and `missing`, those the run has no report of. Empty when
    nothing is wrong with them. None when the run proves nothing for a reason beyond
    them, which correcting them would not change: it could not complete, tests skipped
    themselves or hung, existing tests failed, or tests it did not add did not run.
    `changed` are repository tests a repair corrected, which may fail or pass here."""
    if result['status'] == 'error' or result['tracked'] is None:
        return None
    if result['skipped'] or hung_tests(result):
        return None
    tracked = result['tracked']
    existing = result['failures'] + result['errors'] - sum(
        tracked[case]['failed'] for case in {*added, *(changed or [])} if case in tracked)
    missing = list(result['missing_tests'] or [])
    if existing or any(case not in added for case in missing):
        return None
    missing += [case for case in added
                if case not in missing and tracked.get(case, {'tests': 0})['tests'] == 0]
    passing = [case for case in added if case not in missing
               and tracked[case]['failed'] < tracked[case]['tests']]
    return {kind: cases for kind, cases in (('passing', passing), ('missing', missing))
            if cases}


# What the author of a suite whose added tests did not fail in the baseline run is asked
# to do.
REPRODUCE_INSTRUCTIONS = (
    'The tests in `broken_tests` are regression tests you added, and the baseline run '
    'against the code without the change shows them written wrong. Those in '
    '`passing_tests` passed there, so they do not reproduce the problem the brief describes: '
    'each one has to assert the behaviour the brief requires, which that code does not have '
    'yet, and so fail there. Those in `missing_tests` did not run at all, as when the file '
    'is not collected, the test is not discovered, or it does not compile: make each one '
    'run. Change only these tests. Never make one fail by asserting what the brief does '
    'not state, nor by failing unconditionally: it must pass once the problem is fixed. A '
    'test of `passing_tests` whose expectation already holds there, as when that code '
    'already meets that part of the criterion or the seam the change added already gives '
    'the expected result, cannot fail there whatever it asserts: remove it instead, unless '
    'the brief says that this very behaviour is what is wrong or it is the last test of its '
    'criterion, which stays.')


# What the author is told in addition when the tests were corrected for code review findings
# after the fix: a test a finding asked for may observe what the code already did.
CORRECTED_REPRODUCE_INSTRUCTIONS = (
    ' These tests were corrected for the code review `findings` given with them. A test you '
    'added for a finding that passes without the change shows that the code already behaved '
    'as the finding asked: remove that test instead of making it fail, unless the brief says '
    'that this very behaviour is what is wrong.')


def reproduce_request(wrong: dict[str, list[str]], attempt: int,
                      findings: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """What the author of a suite receives to correct the added tests its baseline run
    showed written `wrong` (as `unreproducing_tests` gives them): a repair that may change
    those tests alone. `findings` are the code review findings the author corrected the
    suite for after the fix, when it was; it may then remove a test one of them asked for."""
    cases = [*wrong.get('passing', []), *wrong.get('missing', [])]
    request = {'attempt': attempt, 'reproduce': True, 'instructions': REPRODUCE_INSTRUCTIONS,
               'test_failures': [], 'failing_tests': 0,
               'passing_tests': wrong.get('passing', [])[:NAMED_TESTS * 6],
               'missing_tests': wrong.get('missing', [])[:NAMED_TESTS * 6],
               'broken_tests': [case_ref(case) for case in cases]}
    if findings:
        request['instructions'] += CORRECTED_REPRODUCE_INSTRUCTIONS
        request['findings'] = findings
    return request


def case_ref(case: str) -> dict[str, str]:
    """A test as reports name it, from its identity (`class_name#name`, as each language's
    `case_id` makes it)."""
    class_name, _, name = case.partition('#')
    return {'class_name': class_name, 'name': name}


def _hung_tests(run: SuiteRun, prefix: bool) -> str | None:
    """Why a baseline run whose tests the runner had to stop proves nothing. Such a test
    waited without a bound of its own for what the code does not do yet: it fails here
    without saying what was missing, costs the run its whole per-test limit, and enough
    of them leave the run no time to finish."""
    hung = [f'{item["class_name"]}#{item["name"]}' for item in hung_tests(run.result)]
    if not hung:
        return None
    named = f'{run.name[0].upper()}{run.name[1:]}: ' if prefix else ''
    return (f'{named}Tests the runner stopped at its per-test time limit in the baseline '
            f'run: {", ".join(hung[:NAMED_TESTS])} ({len(hung)}). A test that waits for '
            'what the change is to do has to give up after a few seconds and fail saying '
            'what did not happen; write the tests again with such a bound.')


SKIP_REASON_CHARS = 300


def named_skips(result: VerificationResult) -> str:
    """The first skipped tests of `result` with the reasons their reports give, for the
    author who has to make them run; empty for a result recorded without them."""
    skips = result.get('test_skips') or []
    if not skips:
        return ''
    named = '; '.join(
        f'{item["class_name"]}#{item["name"]}'
        + (f' (skip reason: {" ".join(item["message"].split())[:SKIP_REASON_CHARS]})'
           if item['message'].strip() else '')
        for item in skips[:NAMED_TESTS])
    more = len(skips) - NAMED_TESTS
    return f' ({named}{f"; {more} more" if more > 0 else ""})'


def unproven_green(result: VerificationResult | None,
                   component: VerificationResult | None = None) -> str | None:
    """Why a passed run of a change's suites does not show the change working: a test that
    did not run, such as one skipped by an assumption once the fix is in, passed nothing.
    `component` is the run of a change's component tests, and `result` is None when the
    change has no contract tests to run."""
    for run, named in ((result, ''), (component, 'Component tests: ')):
        if run is None:
            continue
        if run['skipped']:
            return (f'{named}Tests skipped in the run against the changed service: '
                    f'{run["skipped"]}{named_skips(run)}. Every test of the suite has to run '
                    'and pass: remove the skip, or whatever makes the test skip itself, '
                    'rather than the test.')
        if run['missing_tests']:
            return (f'{named}Tests of the suite that did not run against the changed service: '
                    f'{", ".join(run["missing_tests"][:NAMED_TESTS])}.')
    return None


def touched_tests(tests: Mapping[str, Any] | None, released: Iterable[str] = ()) -> list[str]:
    """The repository's tests an API change's suite changed or removed that still have to
    be proved no longer supported: all of them but those the code review `released`."""
    if not tests:
        return []
    left = set(released)
    return [case for case in (*tests.get('changed_tests', []), *tests.get('removed_tests', []))
            if case not in left]


def named_tests(finding: Mapping[str, Any], cases: Iterable[str]) -> list[str]:
    """Those of `cases`, tests by identity (`module.Class#test`), that a code review finding
    about the tests names: by the test's own name, and by its module or class, in the
    finding's file or summary."""
    if finding.get('target') not in ('tests', 'both'):
        return []
    summary = str(finding.get('summary') or '')
    where = f'{finding.get("path") or ""} {summary}'
    named = []
    for case in cases:
        owner, _, name = case.rpartition('#')
        parts = [part for part in owner.replace('/', '.').split('.') if part]
        if not name or not parts or not re.search(rf'\b{re.escape(name)}\b', summary):
            continue
        # Its class and module, not the root package, which names every test of the suite.
        if any(re.search(rf'\b{re.escape(part)}\b', where)
               for part in (parts[-2:] if len(parts) > 2 else parts[-1:])):
            named.append(case)
    return named


def kept_tests(result: VerificationResult, touched: list[str]) -> list[str]:
    """The repository's tests in `touched`, changed or removed by an API change, that ran
    as they were against the changed service, in `result`, and passed there."""
    tracked = result['tracked']
    if result['status'] == 'error' or tracked is None:
        return []
    return [case for case in touched
            if tracked.get(case, {}).get('tests') and not tracked[case]['failed']]


def restorable_tests(progress: 'DeliveryProgress', released: Iterable[str] = ()) -> list[str]:
    """The repository's tests an API change changed or removed that its passed suite has to
    put back as the repository holds them: all of them ran, as they were, against the
    changed service, and these still passed there. Empty when verification did not pass,
    or when some did not run or could not be run, which no restore settles. Those the code
    review `released` are not put back."""
    result, tests, verification = (progress.existing_tests, progress.tests,
                                   progress.verification)
    if not result or not tests or not verification or verification['status'] != 'passed':
        return []
    touched = touched_tests(tests, released)
    tracked = result['tracked']
    if result['status'] == 'error' or tracked is None or any(
            not tracked.get(case, {}).get('tests') for case in touched):
        return []
    return kept_tests(result, touched)


def judge_kept(result: VerificationResult, touched: list[str]) -> str | None:
    """Why an API change may not publish its suite: `touched` are the repository's tests
    it changed or removed, and `result` their run, as they were, against the changed
    service. One that still passes there is still supported by the new contract."""
    tracked = result['tracked']
    if result['status'] == 'error' or tracked is None:
        return "The repository's tests could not be run against the changed service."
    unrun = [case for case in touched if not tracked[case]['tests']]
    if unrun:
        # A test that did not run was not seen to fail, so nothing allows its change.
        return ('Tests of the repository that were changed or removed did not run, as they '
                f'were, against the changed service: {", ".join(unrun[:NAMED_TESTS])} '
                f'({len(unrun)}). Nothing shows that the new contract no longer supports them.')
    kept = kept_tests(result, touched)
    if not kept:
        return None
    return ('Tests of the repository that the changed service still passes were changed or '
            f'removed: {", ".join(kept[:NAMED_TESTS])} ({len(kept)}). A test the new contract '
            'still supports has to stay as it is.')


@dataclass
class DeliveryState:
    """Workflow input and query result; a manual retry starts a new run from it."""

    spec: SurfaceTaskSpec
    progress: FlowProgress = field(default_factory=FlowProgress)
    retry_stage: RetryStage | None = None
    # The user's instructions about open review findings, which start a new run of fix
    # rounds, verification and code review on the delivered sources.
    instructions: str | None = None
    # A run that only records the progress as it is given, such as the user's acceptance
    # of open review findings.
    record_only: bool = False
    # The comment ID of the pull request mention whose fix request this run carries out,
    # with its text as the instructions, and its comment type: conversation and inline
    # review comments are numbered apart, so only both identify a comment. A state from
    # before the type was recorded has none.
    mention: int | None = None
    mention_type: str | None = None
    # The criteria a test author found unobservable where they were routed, with its
    # reasons: a retry of the tests routes them again told so, so the new stubs name
    # what the author lacked, such as collaborators the seam calls by name.
    declined_routes: dict[str, Any] | None = None
    # Whether the last routing found parts beside the service in the repository, such as
    # a web client, whose seams or pages could show a criterion.
    routing_parts: bool = False
    # The mentions waiting for their round, in the order they arrived, each as
    # [comment type, comment ID]; a state from before has bare comment IDs.
    mention_queue: list[Any] = field(default_factory=list)
    # The instructions of a requested documentation fix whose run ended without a push,
    # kept apart from the mention bookkeeping: retrying the documentation stage carries
    # out that fix again instead of the original task. Cleared once documentation is
    # written and checked.
    documentation_fix: str | None = None
    # The fix of a code delivery from the user's instructions or a mention's comment,
    # kept from when its round starts until its correction passed verification: its
    # instructions, the open findings it came with, its review round number and, for a
    # mention, the comment it refers to. Retrying the server or tests stage after it
    # failed carries out that fix again on the delivered sources, not the original task.
    code_fix: dict[str, Any] | None = None
    # The repository's tests that retrying the tests stage of an API change has its test
    # author put back as the repository holds them, told why: those its rejected suite
    # changed or removed that the changed service still passed. Set by the retry.
    restore_tests: list[str] = field(default_factory=list)
    # The repository's tests an API change was seen to keep supporting: each ran, as the
    # repository holds it, against the changed service and passed. Every later author of
    # the delivery, a repair included, has to leave them as the repository holds them.
    kept_tests: list[str] = field(default_factory=list)
    # Those of them a code review finding found wrong against the contract, such as one
    # that passed only because what it asserts never ran: the test author may change them
    # as the finding says, and they are no longer proved unsupported.
    released_tests: list[str] = field(default_factory=list)
    # Review findings that failing repository tests no author of the delivery may change
    # contradict, as an analysis of the failed checks found them: each with the finding's
    # `summary`, `target` and `path`, the `tests` and the `reason`. Such a finding is not
    # sent for another correction; it is left open, saying why.
    finding_conflicts: list[dict[str, Any]] = field(default_factory=list)
    # Raised once the run has done its work and waits for the user's next decision; a
    # restart continues the delivery as a new run of the same workflow.
    waiting: bool = False
    # The failed CI this run fixes on its own, with the failed checks' logs as its
    # instructions: {'commit': the pushed commit whose checks failed, 'round': its
    # number}. Cleared when the round ends.
    ci_fix: dict[str, Any] | None = None
    # Set for the delivery stage of a task flow created before the task was specified: it
    # waits for its task flow to start it.
    pending: bool = False
    # The remote commits a push conflicted with that this run's automatic fix round takes
    # into the sources, its instructions saying what they changed: {'commit': the remote
    # branch's tip, 'files': the conflicting paths, 'round': its number in a row}. Its
    # push merges that tip with the conflicting files as the sources have them. Cleared
    # when the round ends.
    merge_fix: dict[str, Any] | None = None
    # How many automatic CI fix rounds ran in a row, up to MAX_CI_FIX_ROUNDS.
    ci_fixes: int = 0
    # What the CI left failing on each pushed commit of the automatic fix rounds in a
    # row, the failure before the first round included (app.delivery.rounds): whether
    # another round is worth it is decided from it.
    ci_history: list[RoundOutcome] = field(default_factory=list)
    # The questions the delivery's agents asked the user, with the answers, in the order
    # they were answered: later agents and the code review are told them, so that what
    # the user decided is not taken for a departure from the requirements. Retries keep
    # them, the most recent MAX_AGENT_ANSWERS only.
    agent_answers: list[AnsweredQuestions] = field(default_factory=list)
    # The questions, not yet answered, which requirement each of the task flow's
    # requirements without a counterpart after a push merged the base branch in
    # corresponds to (REQUIREMENT_QUESTIONS of the publication). They are asked while
    # the delivery waits and carried to its next run until answered or timed out.
    # Not a constructor parameter (init=False), so that the class keeps the signature of
    # the published component contract; the payload converter still restores it, and a
    # following run is given it by assignment.
    requirement_mapping: list[dict[str, Any]] = field(default_factory=list, init=False)


def mention_key(item: Any) -> tuple[str | None, int]:
    """The identity of a queued mention: its comment type, None for a bare comment ID
    from a state recorded before the type was, and its comment ID."""
    if isinstance(item, (list, tuple)):
        return item[0], int(item[1])
    return None, int(item)


def is_mention(entry: Mapping[str, Any], key: tuple[str | None, int]) -> bool:
    comment_type, comment_id = key
    return entry['comment_id'] == comment_id and (
        comment_type is None or entry['comment_type'] == comment_type)


def mention_context(spec: Any, progress: Any) -> dict[str, Any]:
    """What a reply to a question about the delivery is based on, besides its code."""
    brief = spec.brief
    return {
        'kind': spec.kind,
        'language': spec.language,
        'requirements': brief['requirements'] if brief else spec.requirements,
        'retired': brief['retired'] if brief else [],
        # The pushed commit the answer reads the code of.
        'repository': spec.repository,
        'publication': progress.publication,
        'verification_status': progress.verification_status,
        'reviews': progress.reviews[-3:],
        'open_findings': progress.open_findings,
    }


STOPPED = 'The delivery was stopped before this stage finished.'
# Marks a mention whose fix round was stopped: the next run of the delivery replies in
# the pull request with that outcome before the mention is settled.
OUTCOME_OWED = 'outcome_owed'


def interrupted(state: DeliveryState) -> DeliveryState:
    """A run stopped from outside, such as a terminated one, as a retry finds it: the
    stage it was in has failed, so the retry of that stage goes on from there."""
    progress = state.progress
    state.waiting = False
    progress.agent_questions = []
    progress.provider_waits = []
    for mention in progress.mentions:
        if mention['status'] in ('classifying', 'running'):
            if mention['status'] == 'running':
                # A reviewer was told its fix round started and is owed its outcome.
                mention[OUTCOME_OWED] = True
            mention['status'] = 'error'
            mention['error'] = STOPPED
    if state.ci_fix is not None:
        # A stopped automatic CI fix is not retried as such: the user retries the stage,
        # or mentions the app with what to fix.
        state.ci_fix = None
        state.instructions = None
    if state.merge_fix is not None:
        # So is a stopped merge fix: retrying the push starts one again.
        state.merge_fix = None
        state.instructions = None
    if state.mention is not None:
        if state.spec.kind == 'docs' and state.instructions:
            # The stopped fix is what retrying the documentation stage carries out.
            state.documentation_fix = state.instructions
        state.mention = None
        state.mention_type = None
        state.instructions = None
    if progress.publication_status == 'running':
        progress.publication_error = STOPPED
        progress.publication_status = 'error'
        progress.pull_request_status = 'skipped'
    elif progress.pull_request_status == 'running':
        progress.pull_request_error = STOPPED
        progress.pull_request_status = 'error'
    elif progress.verification_status == 'reviewing':
        progress.review_error = STOPPED
        progress.verification_status = 'error'
    elif progress.verification_status == 'repairing' and progress.reviews:
        # A correction of review findings; retrying the review goes on from it.
        progress.correction_failed = True
        progress.verification_status = 'error'
    elif progress.routing_status == 'running':
        progress.routing_error = STOPPED
        progress.routing_status = 'error'
        progress.baseline_status = 'skipped'
        progress.verification_status = 'skipped'
    elif progress.verification_status in ('waiting', 'running', 'checking', 'diagnosing',
                                          'repairing'):
        # Before the delivery was verified, the author whose retry starts it over failed.
        if state.spec.kind == 'docs':
            progress.documentation_error = STOPPED
        elif state.spec.kind == 'bugfix':
            progress.tests_error = STOPPED
        elif state.spec.kind == 'maintenance' and maintenance_concerns(state.spec) == 'tests':
            progress.unit_tests_error = STOPPED
        elif state.spec.onboarding or state.spec.kind == 'maintenance':
            progress.implementation_error = STOPPED
        elif not progress.code:
            progress.code_error = STOPPED
        else:
            progress.implementation_error = STOPPED
        progress.verification_status = 'error'
    elif progress.publication_status == 'waiting' and progress.verification_status in (
            'completed', 'not_applicable'):
        # Stopped after the delivery was done and before its push started: retrying the
        # push goes on from there.
        progress.publication_error = STOPPED
        progress.publication_status = 'error'
        progress.pull_request_status = 'skipped'
    # The steps after the stopped stage never run in this run. Left waiting, they would
    # report the delivery as still working, and its retry would stay unavailable.
    if progress.publication_status == 'waiting':
        progress.publication_status = 'completed' if progress.publication else 'skipped'
    if progress.pull_request_status == 'waiting':
        progress.pull_request_status = ('completed' if progress.publication
                                        and progress.pull_request else 'skipped')
    return state


def open_review_findings(progress: DeliveryProgress) -> list:
    """The findings of the last review round: those still open after it."""
    return list(progress.reviews[-1]['findings']) if progress.reviews else []