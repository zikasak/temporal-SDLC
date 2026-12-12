"""The delivery pipeline, entered directly and through the requirements session that
delivers a bugfix or a documentation task."""
# Assertions read optional fields directly: a None there fails the test anyway.
# pyright: reportOptionalSubscript=false, reportOptionalMemberAccess=false
import asyncio
import uuid
from contextlib import asynccontextmanager
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from temporalio import activity
from temporalio.client import WorkflowExecutionStatus, WorkflowUpdateFailedError
from temporalio.exceptions import ApplicationError
from temporalio.service import RPCError
from temporalio.worker import Replayer, Worker

from app.api.routes.requirements import router
from app.api_design import service as api_design_service
from app.api_design.models import ApiModel, empty_api
from app.architecture.workflows import ArchitectureWorkflow
from app.delivery import service as delivery_service
from app.delivery.models import (
    STOPPED, DeliveryProgress, DeliveryState, TaskSpec,
    delivery_id, interrupted,
)
from app.delivery.ci_activities import CHECKS_DENIED, CHECKS_UNAVAILABLE
from app.github.checkout import SNAPSHOT_DIR
from app.delivery.flow.baseline import MAX_BOUND_ROUNDS, MAX_REPRODUCE_ROUNDS
from app.delivery.workflows import DeliveryWorkflow
from app.review.models import MAX_STAGE_REVIEW_ROUNDS
from app.requirements import service as requirements_service
from app.requirements.document import render_requirements_markdown
from app.requirements.models import Requirement, RequirementsState, TaskKind
from app.temporal import sessions
from app.temporal.workflows import ApiDesignWorkflow, RequirementsWorkflow
from tests.pipeline import (
    ADDED_COMPONENT_TESTS, ADDED_TESTS, BASELINE_IMAGE, BROKEN_TEST, CHANGED_COMPONENT_IMAGE,
    ADDED_PAGE, ADDED_SEAM, CODE, COMPONENT_IMAGE, PAGE, SEAM, SEAM_IMAGE, FakeCodegenWorkflow,
    FakeStages, finished, legacy_patch_markers, patch_ids, stage_workers,
)

TASK_QUEUE = "delivery-test"
DOCUMENT = {"document_id": "0" * 32, "filename": "requirements.md",
            "content_type": "text/markdown", "size_bytes": 10, "revision": 1}
API: ApiModel = {**empty_api(), "endpoints": [{
    "method": "GET", "path": "/rooms", "summary": "S", "description": "", "tag": "",
    "parameters": [], "request_schema": None, "response_status": 200,
    "response_schema": None, "response_array": False, "error_statuses": [],
    "requirement_ids": [],
}]}
# What the repository was published with, as opposed to what the bugfix interview records.
PUBLISHED: list[Requirement] = [{"id": "FR-1", "category": "functional", "title": "Book rooms",
              "description": "Guests book rooms.", "priority": "must"}]
CONTRACT = {
    "language": "java", "api": API, "requirements": PUBLISHED,
    "requirements_document": render_requirements_markdown(PUBLISHED, "A hotel."),
}
NO_CONTRACT = "The repository has no readable contract in contracts/."
ORIGINAL = ("sha256:" + "a" * 64, "sha256:" + "b" * 64)
REPAIRED = ("sha256:" + "c" * 64, "sha256:" + "d" * 64)


class FakeActivities(FakeStages):
    def __init__(self) -> None:
        super().__init__()
        self.has_contract = True
        # The kind the user names in the interview.
        self.kind = "bugfix"
        # What a maintenance task concerns, as its user said it.
        self.concerns = "code"
        # Requirements of the repository's contract the interview ends.
        self.retired: list[dict[str, Any]] = []
        # A second acceptance criterion of the brief, by its ID, if any.
        self.second_requirement: str | None = None
        # How GitHub reports the delivery's pull request when the service reads it.
        self.pull_request_state: str | None = 'open'

    @activity.defn(name="requirements_turn")
    async def requirements_turn(
        self, messages: list[dict[str, Any]], requirements: list[dict[str, Any]],
        kind: str | None, retired: list[dict[str, Any]], concerns: str | None = None,
    ) -> dict[str, Any]:
        self.turns += 1
        second = [{"id": self.second_requirement, "category": "functional",
                   "title": "Closed rooms stay closed", "description": "D", "priority": "must"}
                  ] if self.second_requirement else []
        return {"reply": "Recorded.", "kind": self.kind, "retired": self.retired,
                "concerns": self.concerns if self.kind == "maintenance" else None,
                "requirements": [{
            "id": "FR-1", "category": "functional", "title": messages[-1]["content"],
            "description": "D", "priority": "must",
        }, *second]}

    @activity.defn(name="write_requirements_document")
    async def write_requirements_document(
        self, session_id: str, messages: list[dict[str, Any]],
        requirements: list[dict[str, Any]], retired: list[dict[str, Any]],
    ) -> dict[str, Any]:
        self.documented = requirements
        self.documented_retired = retired
        return DOCUMENT

    @activity.defn(name="read_requirements_document")
    async def read_requirements_document(self, session_id: str, document_id: str) -> str:
        return "# Brief"

    @activity.defn(name="register_session")
    async def register_session(self, session_id: str) -> None:
        pass

    @activity.defn(name="update_repository_checkout")
    async def update_repository_checkout(self, session_id: str,
                                         repository: dict[str, Any]) -> dict[str, Any]:
        if self.fail_checkout:
            raise ApplicationError("clone rejected", non_retryable=True)
        # The branch's latest commit holds the contract.
        self.has_contract = True
        return {"commit": "2" * 40}

    @activity.defn(name="read_repository_contract")
    async def read_repository_contract(self, session_id: str) -> dict[str, Any]:
        if not self.has_contract:
            raise ApplicationError(NO_CONTRACT, type="ContractError", non_retryable=True)
        return CONTRACT

    @activity.defn(name="architecture_turn")
    async def architecture_turn(self, state: Any) -> dict[str, Any]:
        return {"reply": "Draft ready.", "structure": {
            "components": [{"name": "Rooms API", "responsibilities": ["Book rooms"]}],
            "data_flows": [], "technology_choices": [{"topic": "Storage", "choice": "Memory"}]}}

    @activity.defn(name="write_architecture_document")
    async def write_architecture_document(self, session_id: str, structure: dict[str, Any]
                                          ) -> dict[str, Any]:
        return {**DOCUMENT, "filename": "architecture.md", "json": DOCUMENT}

    @activity.defn(name="api_design_turn")
    async def api_design_turn(self, state: Any) -> dict[str, Any]:
        return {"reply": "Draft ready.", "api": API, "language": "java"}

    @activity.defn(name="write_openapi_document")
    async def write_openapi_document(self, session_id: str, api: dict[str, Any]
                                     ) -> dict[str, Any]:
        return DOCUMENT


@pytest.fixture
def env(temporal_server):
    """The dev server: deliveries start their code generation with the repository's
    search attributes, which the time-skipping server cannot register, and it tells a
    parent that its child was terminated and terminates children with their parent. No
    test here needs time skipped."""
    return temporal_server


@pytest.fixture
async def worker(env, monkeypatch):
    async with workers(env, monkeypatch) as activities:
        yield activities


@pytest.fixture
def server(env):
    return env


@pytest.fixture
async def live(server, monkeypatch):
    async with workers(server, monkeypatch) as activities:
        yield activities


@asynccontextmanager
async def workers(env, monkeypatch):
    activities = FakeActivities()

    async def connect():
        return env.client

    for module in (requirements_service, api_design_service, delivery_service, sessions):
        monkeypatch.setattr(module, "connect_temporal", connect)

    async def pull_request_state(full_name: object, number: object) -> str | None:
        # GitHub's answer about the delivery's pull request, without its connection.
        return activities.pull_request_state

    monkeypatch.setattr(delivery_service, "_pull_request_state", pull_request_state)
    async with Worker(
        env.client, task_queue=TASK_QUEUE,
        workflows=[RequirementsWorkflow, ArchitectureWorkflow, ApiDesignWorkflow,
                   DeliveryWorkflow],
        activities=[activities.requirements_turn, activities.write_requirements_document,
                    activities.read_requirements_document, activities.read_repository_contract,
                    activities.register_session,
                    activities.checkout_repository, activities.update_repository_checkout,
                    activities.publish_repository, activities.publish_documentation,
                    activities.write_pull_request_text, activities.open_pull_request,
                    activities.commit_checks, activities.pull_request_checks,
                    activities.ci_failure_report,
                    activities.comment_pull_request,
                    activities.architecture_turn, activities.write_architecture_document,
                    activities.api_design_turn, activities.write_openapi_document],
    ), stage_workers(env, activities):
        yield activities


async def deliver(env, repository=None, language: str | None = "java",
                  kind: TaskKind = "new_service", session_id: str | None = None):
    """Start the delivery of a one-endpoint service, as a finished design does."""
    session_id = session_id or f"api-design-session-{uuid.uuid4().hex}"
    spec = TaskSpec(session_id=session_id, requirements=[],
                    requirements_document="# Requirements", api=API, document_id="0" * 32,
                    kind=kind, language=language, repository=repository,
                    checkout={"commit": "1" * 40} if repository else None)
    await env.client.start_workflow(DeliveryWorkflow.run, DeliveryState(spec=spec),
                                    id=delivery_id(session_id), task_queue=TASK_QUEUE)
    return session_id


async def delivered(env, session_id: str) -> DeliveryProgress:
    return await finished(env, session_id)


# Only a documentation task is pushed without a check of it.
@pytest.mark.parametrize("outcome", ["error", "not_implemented"])
async def test_unverified_sources_are_not_pushed(env, worker, outcome, repository_selection):
    worker.verification_result = outcome
    state = await delivered(env, await deliver(env, repository_selection))
    assert state.publication_status == "skipped" and not worker.published


async def test_failing_checks_are_repaired_from_their_analysis_before_the_push(
        env, worker, repository_selection):
    worker.checks_results = ['failed', 'passed']
    state = await delivered(env, await deliver(env, repository_selection))
    # The checks run once the contract tests pass, and again after the repair.
    assert worker.checks_runs == ['failed', 'passed']
    assert worker.checks_after[0][-1] == 'verification'
    # Only the excerpt of the failed run reached the LLM, and its analysis the author.
    assert worker.analysed == ['E   AttributeError: module has no attribute TASK_QUEUE']
    [(target, repair)] = worker.repairs
    assert target == 'implementation'
    assert repair['checks'] == 'E   AttributeError: module has no attribute TASK_QUEUE'
    assert repair['instructions'].startswith('Stop patching TASK_QUEUE in tests/test_x.py.')
    assert 'tests/test_x.py' in repair['instructions']
    assert state.repairs[0]['summary'] == (
        "The repository's checks failed: A test patches a removed attribute.")
    # No diagnosis: the checks are the repository's own, and its code is what failed.
    assert not worker.diagnosed
    assert state.checks['status'] == 'passed' and state.verification_error is None
    assert state.publication_status == 'completed' and worker.published
    # Either author may have been the one to fix it.
    assert worker.analysed_authors == [['implementation', 'unit_tests']]


async def test_checks_failing_on_a_test_the_change_rightly_altered_go_to_the_unit_tests_author(
        env, worker, repository_selection):
    worker.checks_results = ['failed', 'passed']
    worker.analysis_targets = ['unit_tests']
    state = await delivered(env, await deliver(env, repository_selection))
    # The test side corrects the repository's own tests, from the analysis and the output
    # alone; the code's author is not run again.
    [(target, repair)] = worker.repairs
    assert target == 'unit_tests'
    assert repair['checks'] == 'E   AttributeError: module has no attribute TASK_QUEUE'
    assert repair['instructions'].startswith('Stop patching TASK_QUEUE in tests/test_x.py.')
    assert worker.stages.count('implementation') == 1
    assert [item['target'] for item in state.repairs] == ['unit_tests']
    assert state.unit_tests['changed'] and state.unit_tests_error is None
    assert state.checks['status'] == 'passed' and state.publication_status == 'completed'


async def test_a_failed_unit_tests_author_is_retried_and_the_checks_run_again(
        env, worker, repository_selection):
    worker.checks_results = ['failed']
    worker.analysis_targets = ['unit_tests']
    worker.fail_unit_tests = True
    handle, state = await maintained(env, worker, repository_selection)
    assert state.unit_tests_error and state.publication_status == 'skipped'
    # A task about the code changes no code when retried for its unit tests.
    worker.fail_unit_tests = False
    worker.checks_results = ['passed']
    await requirements_service.retry_generation(handle.id, 'unit_tests')
    state = await delivered(env, handle.id)
    assert worker.stages == ['implementation', 'unit-tests']
    assert state.unit_tests_error is None and state.checks['status'] == 'passed'
    assert state.publication_status == 'completed'


async def test_the_review_runs_beside_the_checks_and_failed_checks_discard_it(
        env, worker, repository_selection):
    finding = {'summary': 'The handler swallows errors.', 'target': 'implementation',
               'reason': 'The contract requires a 500.', 'path': 'backend/app/main.py'}
    # The review beside the failed checks finds something in code their repair changes;
    # the one beside the passing checks finds nothing.
    worker.review_findings = [[finding], []]
    worker.checks_results = ['failed', 'passed']
    worker.checks_await_review = True
    state = await delivered(env, await deliver(env, repository_selection))
    assert worker.reviews_beside_checks == [True, True]
    # Only the review of the code as pushed is a round: its finding was never corrected.
    assert state.reviews == [{'round': 1, 'findings': []}]
    assert [item['summary'] for item in state.repairs] == [
        "The repository's checks failed: A test patches a removed attribute."]
    assert state.verification_status == 'completed'
    assert state.publication_status == 'completed' and worker.published


CLOSED_FLOWS = 'component-tests/tests/test_closed_flows.py::test_a_mention_starts_a_new_flow'


async def test_a_finding_failing_tests_no_author_may_change_contradict_is_left_open_saying_why(
        env, worker, repository_selection):
    question = {'summary': 'A question on a closed pull request starts a new fix flow.',
                'target': 'implementation', 'reason': 'The contract answers it in place.',
                'path': 'backend/app/delivery/service.py'}
    # The review words the finding anew each time it reports it again.
    reworded = {**question, 'summary': 'Questions on closed pull requests still start flows.',
                'repeats': 1}
    worker.review_findings = [[question], [reworded]]
    # The corrected code fails the repository's component tests, which no author of the
    # delivery may change and which assert what the finding requires to change.
    worker.checks_results = ['passed', 'failed', 'passed']
    worker.analysis_conflict = {'finding': 1, 'tests': [CLOSED_FLOWS],
                                'reason': 'They expect every mention to start a new flow.'}
    session_id = await deliver(env, repository_selection)
    state = await delivered(env, session_id)
    # The analysis of the failure was told the finding being corrected.
    assert worker.analysed_findings == [[{'summary': question['summary'],
                                          'path': question['path']}]]
    # The checks repair keeps what those tests assert; the finding is not sent again.
    assert [stage for stage, _ in worker.repairs] == ['implementation', 'implementation']
    assert 'Keep the behaviour they assert' in worker.repairs[1][1]['instructions']
    assert state.verification_status == 'findings_open' and state.open_findings
    unresolved = (
        'Tests of the repository that no author of this delivery may change fail when it is '
        f'corrected: {CLOSED_FLOWS}. They expect every mention to start a new flow. Change '
        'those tests, or accept the finding.')
    assert state.reviews[-1]['findings'][0].get('unresolved') == unresolved
    assert state.publication_status == 'completed' and worker.published

    # The user's instructions go to the author with the finding; reported again after
    # them, it is known as the same conflict, not sent for yet another correction.
    await delivery_service.instruct_findings(session_id, 'Answer questions in place.')
    state = await delivered(env, session_id)
    # Only the instructed correction ran, by both authors as instructions go to both.
    assert sorted(stage for stage, _ in worker.repairs[2:]) == ['implementation', 'tests']
    assert state.reviews[-1]['findings'][0].get('unresolved') == unresolved


async def test_checks_failed_by_the_sandbox_are_reported_not_repaired(
        env, worker, repository_selection):
    worker.checks_results = ['failed']
    worker.analysis_cause = 'environment'
    state = await delivered(env, await deliver(env, repository_selection))
    # No author can install what the sandbox lacks: no repair round, and the delivery goes on.
    assert worker.checks_runs == ['failed'] and not worker.repairs
    assert state.checks['status'] == 'error'
    assert state.checks['error'] == ("The repository's checks could not run in the sandbox: "
                                     'A test patches a removed attribute.')
    assert state.verification_error is None
    assert state.publication_status == 'completed' and worker.published


async def test_checks_rounds_are_judged_apart_from_the_failed_tests_before_them(
        env, worker, repository_selection):
    # One contract test fails, then the checks report 2 and 3 other failed tests: two
    # counts of tests, and a growth once, not twice from the contract test's single one.
    worker.verification_results = ['failed', 'passed']
    worker.diagnoses = ['implementation']
    worker.checks_results = ['failed', 'failed', 'passed']
    worker.checks_failures = [2, 3]
    state = await delivered(env, await deliver(env, repository_selection))
    assert worker.checks_runs == ['failed', 'failed', 'passed']
    assert [item['target'] for item in state.repairs] == ['implementation'] * 3
    assert state.verification_error is None
    assert state.publication_status == 'completed' and worker.published


async def test_checks_that_keep_failing_the_same_way_end_the_rounds_unpushed(
        env, worker, repository_selection):
    worker.checks_results = ['failed']
    state = await delivered(env, await deliver(env, repository_selection))
    assert len(worker.repairs) == 3 and len(worker.checks_runs) == 4
    assert state.verification_error == (
        "The repository's checks still fail (A test patches a removed attribute) after 3 "
        'automatic repair rounds. The same failures remained after 3 rounds of fixes in a '
        'row.')
    assert state.checks['status'] == 'failed'
    assert state.publication_status == 'skipped' and not worker.published


async def test_checks_that_could_not_run_do_not_hold_the_delivery_back(
        env, worker, repository_selection):
    worker.checks_results = ['error']
    state = await delivered(env, await deliver(env, repository_selection))
    assert state.checks['status'] == 'error' and not worker.repairs
    assert state.publication_status == 'completed'


async def test_failed_tests_send_the_diagnosed_side_back_until_verification_passes(env, worker):
    worker.verification_results = ['failed', 'failed', 'passed']
    worker.diagnoses = ['tests', 'implementation']
    state = await delivered(env, await deliver(env))
    assert state.verification['status'] == 'passed'
    assert state.verification_status == 'completed' and state.verification_error is None
    assert [(item['attempt'], item['target']) for item in state.repairs] == [
        (1, 'tests'), (2, 'implementation')]
    assert state.repairs[0]['summary'] == 'The tests is wrong.'
    # Every diagnosis sees the contracts and the verification that just failed.
    assert [item['verification']['status'] for item in worker.diagnosed] == ['failed', 'failed']
    assert worker.diagnosed[0]['api_design']['endpoints'][0]['path'] == '/rooms'
    assert worker.diagnosed[0]['requirements_document'] == '# Requirements'
    # Only the blamed side is rewritten each round, with the verdict and its failing tests.
    assert [stage for stage, _ in worker.repairs] == ['tests', 'implementation']
    tests_repair, service_repair = (repair for _, repair in worker.repairs)
    assert tests_repair['instructions'] == 'Correct the tests.'
    # The test author may change the tests the diagnosis found broken, and no others.
    assert tests_repair['broken_tests'] == state.repairs[0]['tests'] == [BROKEN_TEST]
    assert 'broken_tests' not in service_repair and state.repairs[1]['tests'] == []
    assert tests_repair['test_failures'][0]['name'] == 'lists'
    assert 'service_log' not in tests_repair
    assert service_repair['service_log'] == 'NullPointerException'
    # Each verification runs the images as they stand after the preceding repair.
    assert worker.verified_images == [ORIGINAL, (ORIGINAL[0], REPAIRED[1]), REPAIRED]
    assert (state.implementation['image_id'], state.tests['image_id']) == REPAIRED
    # Only a change to an existing service has a baseline to hold its tests against.
    assert state.baseline_status == 'not_applicable' and not worker.baselines


async def test_repair_stops_once_rounds_leave_the_same_failures(env, worker):
    worker.verification_result = 'failed'
    state = await delivered(env, await deliver(env))
    # Each round left the very failure it was to fix: the third such round ends them,
    # well below the ceiling of rounds.
    assert len(state.repairs) == len(worker.repairs) == 3
    assert len(worker.verified_images) == 4
    assert state.verification['status'] == 'failed' and state.verification_status == 'completed'
    assert state.verification_error == (
        'Tests still fail after 3 automatic repair rounds. The same failures remained after '
        '3 rounds of fixes in a row.')
    assert state.repair_decision['go'] is False and state.repair_decision['rounds'] == 3


async def test_a_run_that_could_not_complete_runs_once_more(env, worker):
    worker.verification_results = ['error', 'passed']
    state = await delivered(env, await deliver(env))
    assert state.verification['status'] == 'passed' and state.verification_status == 'completed'
    assert worker.verified_images == [ORIGINAL, ORIGINAL] and not worker.diagnosed


async def test_a_correction_that_did_not_pass_goes_on_when_retried(env, worker):
    finding = {'summary': 'Rooms are listed unsorted.', 'target': 'implementation',
               'reason': 'The service orders them.'}
    worker.review_findings = [[finding], []]
    # Verified, reviewed, corrected; then the corrected delivery cannot be verified twice.
    worker.verification_results = ['passed', 'error', 'error', 'passed']
    session_id = await deliver(env)
    state = await delivered(env, session_id)
    assert state.correction_failed and state.verification_status == 'error'
    assert state.verification_error == 'Verification failed after correcting the review findings.'
    assert [stage for stage, _ in worker.repairs] == ['implementation']

    await delivery_service.retry(session_id, 'review')
    state = await delivered(env, session_id)
    # Only verified again, not corrected again, and then reviewed again.
    assert [stage for stage, _ in worker.repairs] == ['implementation']
    assert len(worker.verified_images) == 4 and worker.verified_images[-1] == (REPAIRED[0], ORIGINAL[1])
    assert not state.correction_failed and state.verification_error is None
    assert state.verification_status == 'completed'
    assert [item['findings'] for item in state.reviews] == [[finding], []]


async def test_a_retried_correction_restores_repository_tests_the_service_passes_again(env, worker, repository_selection):
    finding = {'summary': 'Instructions are not limited.', 'target': 'implementation',
               'reason': 'The service checks them.'}
    worker.review_findings = [[finding], []]
    lists, books = "com.example.RoomsTest#lists", "com.example.RoomsTest#books"
    worker.rewritten_tests = [lists, books]
    # The corrected service passes one rewritten test again, as the repository held it.
    worker.passing_after_correction = [lists]
    session_id = await deliver(env, repository_selection, kind="api_change")
    state = await delivered(env, session_id)
    assert state.correction_failed and "still passes were changed or removed" in (state.verification_error or '')

    retried = await delivery_service.retry(session_id, 'review')
    # The page sees the correction going on, not its failure.
    assert not retried.correction_failed and retried.verification_status == 'repairing'
    state = await delivered(env, session_id)
    # Verifying the same suite again would fail the same way: the test author puts the
    # test back, told why; the implementation is not corrected again.
    assert [stage for stage, _ in worker.repairs] == ['implementation', 'tests']
    review = worker.repairs[-1][1]['review']
    assert review['restore'] == [lists] and lists in review['findings'][0]['summary']
    assert worker.existing_runs[-1] == ("repository-tests", [books])
    assert not state.correction_failed and state.verification_error is None
    assert state.verification_status == 'completed' and state.publication_status == 'completed'


async def test_a_retried_correction_tells_the_test_author_which_test_skipped_and_why(env, worker, repository_selection):
    finding = {'summary': 'Instructions are not limited.', 'target': 'implementation',
               'reason': 'The service checks them.'}
    worker.review_findings = [[finding], []]
    # The corrected delivery passes, but one of its tests skipped itself.
    worker.verification_results = ['passed', 'skipped', 'passed']
    session_id = await deliver(env, repository_selection, kind="api_change")
    state = await delivered(env, session_id)
    assert state.correction_failed
    assert 'RoomsTest#books (skip reason: GitHub is not configured)' in (state.verification_error or '')

    await delivery_service.retry(session_id, 'review')
    state = await delivered(env, session_id)
    # The same suite would skip the same test again: its author is told which one and why.
    assert [stage for stage, _ in worker.repairs] == ['implementation', 'tests']
    summary = worker.repairs[-1][1]['review']['findings'][0]['summary']
    assert 'RoomsTest#books (skip reason: GitHub is not configured)' in summary
    assert not state.correction_failed and state.verification_error is None
    assert state.publication_status == 'completed'


async def test_a_finding_reported_again_is_corrected_again_once_then_left_open_saying_why(
        env, worker, repository_selection):
    unsorted = {'summary': 'Rooms are listed unsorted.', 'target': 'implementation',
                'reason': 'The service orders them.', 'path': 'service/Rooms.java'}
    again = {**unsorted, 'summary': 'GET /rooms still does not sort.', 'repeats': 1}
    paged = {'summary': 'GET /rooms ignores the page size.', 'target': 'implementation',
             'reason': 'The service pages.'}
    worker.review_findings = [[unsorted], [again], [again], [paged], []]
    session_id = await deliver(env, repository_selection)
    state = await delivered(env, session_id)
    # Reported again after its correction, the finding goes back to its author once, told
    # so; reported after that second correction too, it is left to the user.
    assert [stage for stage, _ in worker.repairs] == ['implementation', 'implementation']
    assert worker.repairs[1][1]['review']['findings'] == [
        {'summary': again['summary'], 'reason': again['reason'], 'path': again['path'],
         'reported_again': True}]
    assert state.verification_status == 'findings_open' and state.open_findings
    assert [item['findings'] for item in state.reviews[:2]] == [[unsorted], [again]]
    assert state.reviews[2]['findings'] == [
        {**again, 'unresolved': 'Corrected 2 times in this run, and the review still finds it.'}]
    assert worker.published_findings == state.reviews[2]['findings']
    # Each review knew the finding as last corrected, under the same number.
    assert 'previous_findings' not in worker.reviewed[0]
    assert worker.reviewed[1]['previous_findings'] == [
        {'number': 1, 'summary': unsorted['summary'], 'target': 'implementation',
         'path': 'service/Rooms.java'}]
    assert worker.reviewed[2]['previous_findings'] == [
        {'number': 1, 'summary': again['summary'], 'target': 'implementation',
         'path': 'service/Rooms.java'}]

    await delivery_service.instruct_findings(session_id, 'Sort by room number.')
    state = await delivered(env, session_id)
    # Every round of the instructed run reviews under the user's instructions, and knows
    # the findings corrected from them as well as those corrected since.
    assert [context['instructions'] for context in worker.reviewed[3:]] == [
        'Sort by room number.'] * 2
    assert [item['summary'] for item in worker.reviewed[4]['previous_findings']] == [
        again['summary'], paged['summary']]
    # The author of the next correction never sees the bookkeeping.
    assert worker.repairs[-1][1]['review']['findings'] == [
        {key: value for key, value in paged.items() if key != 'target'}]
    assert state.verification_status == 'completed' and not state.open_findings
    assert 'instructions' in state.reviews[3] and 'instructions' not in state.reviews[4]


async def test_only_a_failed_review_or_correction_is_retried(env, worker):
    session_id = await deliver(env)
    state = await delivered(env, session_id)
    assert state.verification_status == 'completed'
    with pytest.raises(delivery_service.SessionBusy):
        await delivery_service.retry(session_id, 'review')


@pytest.mark.parametrize('broken', ['diagnosis', 'implementation'])
async def test_failed_diagnosis_or_repair_keeps_the_published_images(env, worker, broken):
    worker.verification_results = ['failed', 'passed']
    worker.fail_diagnosis = broken == 'diagnosis'
    worker.release_verification.clear()
    session_id = await deliver(env)
    await asyncio.wait_for(worker.verification_started.wait(), timeout=10)
    # The first build succeeded; only the repair of it fails.
    worker.fail_implementation = broken == 'implementation'
    worker.release_verification.set()
    state = await delivered(env, session_id)
    assert len(worker.verified_images) == 1 and not worker.repairs
    assert state.verification['status'] == 'failed' and state.verification_status == 'completed'
    assert state.implementation['image_id'] == ORIGINAL[0]
    if broken == 'diagnosis':
        assert state.verification_error == 'The failed tests could not be diagnosed. Cause: no verdict.'
        assert state.repairs == [] and state.implementation_error is None
        return
    assert state.implementation_error.startswith('The service could not be implemented or built.')

    # The failed repair is recoverable through the existing manual retry, which
    # rebuilds the service and resumes verification with a clean repair history.
    worker.fail_implementation = False
    await delivery_service.retry(session_id, 'server')
    state = await delivered(env, session_id)
    assert state.verification['status'] == 'passed' and state.repairs == []


@pytest.mark.parametrize('failed', [{'implementation'}, {'tests'}, {'implementation', 'tests'}])
async def test_failed_coding_branches_preserve_other_artifacts(env, worker, failed, repository_selection):
    worker.fail_implementation = 'implementation' in failed
    worker.fail_tests = 'tests' in failed
    session_id = await deliver(env, repository_selection)
    state = await delivered(env, session_id)
    assert state.code == CODE
    assert state.verification_status == 'skipped' and state.verification is None
    assert not worker.verification_started.is_set()
    if 'implementation' in failed:
        assert state.implementation is None
        assert state.implementation_error.startswith("The service could not be implemented or built. Cause: ")
    else:
        assert state.implementation["image_id"] == ORIGINAL[0]
        assert state.implementation_error is None
    if 'tests' in failed:
        assert state.tests is None
        assert state.tests_error.startswith("The service tests could not be generated or built. Cause: ")
    else:
        assert state.tests["image_id"] == ORIGINAL[1]
        assert state.tests_error is None

    # A fresh delivery run retries only the requested failed stage, without
    # regenerating successful siblings.
    for branch in sorted(failed):
        getattr(worker, f'{branch}_started').clear()
        sibling = 'tests' if branch == 'implementation' else 'implementation'
        getattr(worker, f'{sibling}_started').clear()
        stage = 'server' if branch == 'implementation' else 'tests'
        # Refuse a successful stage and a second retry while this one runs.
        if sibling not in failed:
            with pytest.raises(sessions.SessionBusy):
                await delivery_service.retry(session_id, 'tests' if sibling == 'tests' else 'server')
        # Another failure must remain retryable, including across closed runs.
        await delivery_service.retry(session_id, stage)
        still_failed = await delivered(env, session_id)
        assert getattr(still_failed, f'{branch}_error')
        assert still_failed.verification_status == 'skipped'
        assert not getattr(worker, f'{sibling}_started').is_set()
        getattr(worker, f'{branch}_started').clear()
        getattr(worker, f'release_{branch}').clear()
        setattr(worker, f'fail_{branch}', False)
        attempts = await asyncio.gather(
            delivery_service.retry(session_id, stage),
            delivery_service.retry(session_id, stage),
            return_exceptions=True,
        )
        assert sum(isinstance(result, DeliveryProgress) for result in attempts) == 1
        assert sum(isinstance(result, sessions.SessionBusy) for result in attempts) == 1
        await asyncio.wait_for(getattr(worker, f'{branch}_started').wait(), timeout=10)
        with pytest.raises(sessions.SessionBusy):
            await delivery_service.retry(session_id, stage)
        pending = await delivery_service.get_progress(session_id)
        assert getattr(pending, f'{branch}_error') is None
        assert pending.verification_status == 'waiting'
        getattr(worker, f'release_{branch}').set()
        state = await delivered(env, session_id)
        assert getattr(state, branch)['image_id']
        assert getattr(state, f'{branch}_error') is None
        assert not getattr(worker, f'{sibling}_started').is_set()
        assert state.code == CODE
        # The retried stage still works in the session's repository.
        assert getattr(state, branch)['context']['repository'] == repository_selection
    assert state.verification_status == 'completed'
    assert worker.verification_started.is_set()


@pytest.mark.parametrize('first', ['tests', 'implementation'])
async def test_implementation_and_tests_start_before_either_finishes(env, worker, first):
    """Sequential children would leave one activity waiting forever at this barrier."""
    worker.release_implementation.clear()
    worker.release_tests.clear()
    worker.release_verification.clear()
    session_id = await deliver(env)
    try:
        await asyncio.wait_for(asyncio.gather(
            worker.implementation_started.wait(), worker.tests_started.wait(),
        ), timeout=10)
        state = await delivery_service.get_progress(session_id)
        assert state.implementation is None and state.tests is None
        assert state.verification_status == 'waiting'
        assert not worker.verification_started.is_set()
        # Either result is observable while the other branch remains running;
        # verification must not start until the second one succeeds.
        getattr(worker, f'release_{first}').set()
        for _ in range(100):
            state = await delivery_service.get_progress(session_id)
            if getattr(state, first) is not None:
                break
            await asyncio.sleep(0.05)
        assert getattr(state, first) is not None
        assert state.verification is None and not worker.verification_started.is_set()
        worker.release_implementation.set()
        worker.release_tests.set()
        await asyncio.wait_for(worker.verification_started.wait(), timeout=10)
        assert (await delivery_service.get_progress(session_id)).verification_status == 'running'
    finally:
        worker.release_implementation.set()
        worker.release_tests.set()
        worker.release_verification.set()
        await delivered(env, session_id)


async def test_failed_code_generation_can_be_retried(env, worker):
    FakeCodegenWorkflow.fail = True
    session_id = await deliver(env)
    state = await delivered(env, session_id)
    assert state.code is None
    assert state.code_error == "The server code could not be generated. Cause: generator failed."
    assert not worker.implementation_started.is_set() and not worker.tests_started.is_set()
    assert state.verification_status == 'skipped'
    assert not worker.verification_started.is_set()

    with pytest.raises(sessions.SessionBusy):
        await delivery_service.retry(session_id, 'tests')
    FakeCodegenWorkflow.fail = False
    await delivery_service.retry(session_id, 'server')
    state = await delivered(env, session_id)
    assert state.code == CODE and state.code_error is None
    assert state.implementation and state.tests
    assert state.verification_status == 'completed'


async def wait_until(handle, condition) -> RequirementsState:
    for _ in range(100):
        state = await handle.query(RequirementsWorkflow.get_state)
        if condition(state):
            return state
        await asyncio.sleep(0.05)
    raise AssertionError("the session never reached the expected state")


async def specify_bugfix(env, repository) -> Any:
    """A requirements session in which the user described a bugfix; not yet finalized."""
    handle = await env.client.start_workflow(
        RequirementsWorkflow.run,
        RequirementsState(messages=[{"role": "assistant", "content": "Hello"}],
                          repository=repository),
        id=f"requirements-session-{uuid.uuid4().hex}", task_queue=TASK_QUEUE,
    )
    # No message is accepted until the repository is checked out.
    for _ in range(100):
        if (await handle.query(RequirementsWorkflow.get_state)).status == "interviewing":
            break
        await asyncio.sleep(0.05)
    await handle.execute_update(RequirementsWorkflow.send_message, "Rooms double-book")
    return handle


async def fixed(env, repository) -> tuple[Any, DeliveryProgress]:
    """The outcome of delivering a finalized bugfix session."""
    handle = await specify_bugfix(env, repository)
    await handle.execute_update(RequirementsWorkflow.finalize)
    progress = await delivered(env, handle.id)
    # The session stays open while its delivery does.
    assert (await handle.describe()).status == WorkflowExecutionStatus.RUNNING
    assert (await handle.query(RequirementsWorkflow.get_state)).document == DOCUMENT
    return handle, progress


async def test_bugfix_is_delivered_red_to_green_from_the_requirements_session(env, worker, repository_selection):
    handle, state = await fixed(env, repository_selection)
    # No code is generated, and nothing is fixed before the tests are seen to fail.
    assert FakeCodegenWorkflow.languages == [] and state.code is None
    assert worker.stages == ['routing', 'tests', 'baseline', 'baseline-run', 'implementation',
                             'verification']
    assert state.baseline_status == 'reproduced' and state.baseline_error is None
    # Each criterion was routed to the contract tests before any test was written.
    assert state.routing_status == 'routed' and state.routing_error is None
    assert state.routing == {'FR-2': {'route': 'contract', 'reason': 'Route of FR-2.',
                                      'source': 'routing'}}
    # The baseline runs the added tests against the service as the repository holds it.
    assert worker.baselines == [(BASELINE_IMAGE, ORIGINAL[1], ADDED_TESTS)]
    assert worker.verified_images == [ORIGINAL]
    # Both authors work from the repository's contract and the interview's brief.
    brief = {"requirements": (await handle.query(RequirementsWorkflow.get_state)).requirements,
             "requirements_document": "# Brief", "retired": []}
    # The repository's tests were recorded before either author ran.
    assert worker.snapshots == [[]]
    assert brief["requirements"][0]["title"] == "Rooms double-book"
    # The interview numbered it FR-1, which the repository's contract already has. It got
    # its own ID before anything quoted it: the document, the authors and the contract agree.
    assert [item["id"] for item in brief["requirements"]] == ["FR-2"]
    assert worker.documented == brief["requirements"]
    for built in (state.implementation["context"], state.tests["context"]):
        assert built == {
            "requirements": CONTRACT["requirements"], "api_design": API, "language": "java",
            "requirements_document": CONTRACT["requirements_document"], "brief": brief,
            "repository": repository_selection,
        }
    assert state.verification['status'] == 'passed' and state.publication_status == 'completed'
    assert worker.published == [(handle.id, repository_selection["full_name"])]
    # The API is as it was. What the fix required is now required of the service, so
    # that a later task keeps the tests written for it.
    required = [*PUBLISHED, *brief["requirements"]]
    # The repository's architecture is kept: the bugfix carries none.
    assert worker.contract == {**CONTRACT, "requirements": required,
                               "requirements_document": render_requirements_markdown(required, "A hotel."),
                               "architecture": None, "architecture_structure": None}
    assert worker.published_kind == "bugfix"

    # The session API reports the brief with its delivery, and not the contract.
    response = await requirements_service.get_session(handle.id)
    assert response["delivery"]["baseline_status"] == "reproduced"
    assert response["delivery"]["publication"]["branch"] == "generated/abc"
    assert "contract" not in response
    # Such a task has no architecture, nor the API design that follows it.
    assert response["architecture_session_id"] is None


@pytest.mark.parametrize('baseline, status, error', [
    ('not_reproduced', 'not_reproduced', 'com.example.RoomsTest#refusesDoubleBooking (1 of 2)'),
    ('existing_failed', 'error', 'Existing tests failing against the service as the repository holds it: 1'),
    ('skipped', 'error', 'the routing of that criterion to them was wrong'),
    ('left_out', 'error', 'did not run in the baseline run: com.example.RoomsTest#lists (1)'),
    ('error', 'error', 'The baseline run could not complete: The service stopped during '
                       'verification.'),
])
async def test_nothing_is_fixed_unless_the_added_tests_fail_alone(env, worker, baseline, status, error, repository_selection):
    # Added tests that pass without the fix are rewritten once, and pass again.
    rounds = MAX_REPRODUCE_ROUNDS if baseline == 'not_reproduced' else 0
    worker.baseline_results = [baseline] * (1 + rounds) + ['reproduced']
    handle, state = await fixed(env, repository_selection)
    assert [side for side, _ in worker.repairs] == ['tests'] * rounds
    assert state.baseline_status == status and error in state.baseline_error
    assert state.implementation is None and not worker.implementation_started.is_set()
    assert state.verification_status == 'skipped' and state.publication_status == 'skipped'
    assert not worker.published

    # Retrying the tests writes them again and holds them against the baseline again.
    with pytest.raises(sessions.SessionBusy):
        await requirements_service.retry_generation(handle.id, 'server')
    await requirements_service.retry_generation(handle.id, 'tests')
    state = await delivered(env, handle.id)
    # The criteria were routed once: a retry of the tests keeps that routing.
    assert worker.stages.count('routing') == 1
    assert worker.stages[-5:] == ['tests', 'baseline', 'baseline-run', 'implementation', 'verification']
    assert state.baseline_status == 'reproduced' and state.baseline_error is None
    assert state.verification['status'] == 'passed' and state.publication_status == 'completed'


async def test_added_tests_that_pass_without_the_fix_are_sent_back_to_be_rewritten(
        env, worker, repository_selection):
    worker.baseline_results = ['not_reproduced', 'reproduced']
    _, state = await fixed(env, repository_selection)
    # Only the added test that passed goes back to its author, then the baseline again.
    (side, repair), = worker.repairs
    assert side == 'tests' and repair['reproduce'] is True
    assert repair['passing_tests'] == ADDED_TESTS[:1] and repair['missing_tests'] == []
    assert repair['broken_tests'] == [
        {'class_name': 'com.example.RoomsTest', 'name': 'refusesDoubleBooking'}]
    assert 'do not reproduce the problem' in repair['instructions']
    assert worker.stages.count('baseline-run') == 2
    assert worker.stages.index('implementation') > worker.stages.index('baseline-run')
    assert state.baseline_status == 'reproduced' and state.baseline_error is None
    assert state.verification['status'] == 'passed' and worker.published


MISSING_TEST_FINDING = {'summary': 'No test shows that a booking is listed once.',
                        'target': 'tests', 'reason': 'A criterion is untested.'}


async def test_tests_added_for_review_findings_that_pass_without_the_fix_go_back_to_their_author(
        env, worker, repository_selection):
    worker.review_findings = [[MISSING_TEST_FINDING], []]
    # The test the review asked for passes without the fix; its author's next round fails there.
    worker.baseline_results = ['reproduced', 'not_reproduced', 'reproduced']
    _, state = await fixed(env, repository_selection)
    # The reviewer of a bugfix knows that every test it asks for has to fail without the fix.
    assert worker.reviewed[0]['regression'] is True
    (_, corrected), (side, reproduce) = worker.repairs
    assert corrected['review']['findings'] == [
        {key: value for key, value in MISSING_TEST_FINDING.items() if key != 'target'}]
    # The author is told which finding it corrected, and may drop a test of what the code did.
    assert side == 'tests' and reproduce['reproduce'] is True
    assert reproduce['findings'] == corrected['review']['findings']
    assert 'remove that test' in reproduce['instructions']
    assert not state.correction_failed and state.baseline_status == 'reproduced'
    assert state.verification_status == 'completed' and state.publication_status == 'completed'


async def test_a_retried_correction_whose_tests_passed_without_the_fix_does_not_correct_them_again(
        env, worker, repository_selection):
    worker.review_findings = [[MISSING_TEST_FINDING], []]
    worker.baseline_results = (['reproduced'] + ['not_reproduced'] * (1 + MAX_REPRODUCE_ROUNDS)
                               + ['reproduced'])
    handle, state = await fixed(env, repository_selection)
    assert state.correction_failed and state.baseline_status == 'not_reproduced'
    assert [side for side, _ in worker.repairs] == ['tests'] * (1 + MAX_REPRODUCE_ROUNDS)

    await delivery_service.retry(handle.id, 'review')
    state = await delivered(env, handle.id)
    # The finding would only ask for the same test again: the author goes on from the
    # baseline that showed it passing, and the implementation is not corrected again.
    side, retried = worker.repairs[-1]
    assert len(worker.repairs) == 2 + MAX_REPRODUCE_ROUNDS
    assert side == 'tests' and 'review' not in retried and retried['reproduce'] is True
    assert retried['findings'] and retried['passing_tests'] == ADDED_TESTS[:1]
    assert not state.correction_failed and state.baseline_status == 'reproduced'
    assert state.verification_status == 'completed' and state.publication_status == 'completed'


@pytest.mark.parametrize('baseline', ['existing_failed', 'skipped', 'left_out', 'error'])
async def test_a_baseline_the_added_tests_are_not_alone_to_blame_for_is_not_rewritten(
        env, worker, baseline, repository_selection):
    worker.baseline_results = [baseline, 'reproduced']
    _, state = await fixed(env, repository_selection)
    assert worker.repairs == [] and worker.stages.count('baseline-run') == 1
    assert state.baseline_status == 'error' and not worker.published


async def test_component_tests_that_pass_without_the_fix_are_sent_back_to_be_rewritten(
        env, worker, repository_selection):
    worker.routes = [{'FR-2': 'component'}]
    worker.component_baseline_results = ['not_reproduced', 'reproduced']
    _, state = await fixed(env, repository_selection)
    (side, repair), = worker.repairs
    assert side == 'component-tests' and repair['reproduce'] is True
    assert repair['passing_tests'] == ADDED_COMPONENT_TESTS
    assert [item['name'] for item in repair['broken_tests']] == [
        ADDED_COMPONENT_TESTS[0].rpartition('#')[2]]
    assert worker.stages.count('component-baseline') == 2
    assert state.baseline_status == 'reproduced'
    assert state.component_verification['status'] == 'passed'


async def test_a_routing_that_fails_for_a_reason_of_its_own_tells_the_user_why(env, worker, repository_selection):
    worker.fail_routing = 'The component contract does not match the code: Rooms.close'
    handle, state = await fixed(env, repository_selection)
    assert state.routing_status == 'error'
    assert state.routing_error == (
        'It could not be decided which tests can prove the acceptance criteria. '
        'The component contract does not match the code: Rooms.close')


@pytest.mark.parametrize('found_by', ['routing', 'tests', 'failure'])
async def test_a_criterion_no_suite_can_observe_stops_the_bugfix_before_its_tests_run(env, worker, found_by, repository_selection):
    if found_by == 'routing':
        worker.routes = [{'FR-2': 'unobservable'}, {}]
    elif found_by == 'tests':
        worker.declined = ['FR-2']
    else:
        worker.fail_routing = True
    handle, state = await fixed(env, repository_selection)
    # Nothing is run against the service, nothing changes it and nothing is pushed.
    assert worker.stages == (['routing', 'tests'] if found_by == 'tests' else ['routing'])
    assert state.tests is None and state.tests_error is None and state.baseline is None
    assert state.baseline_status == 'skipped' and state.verification_status == 'skipped'
    assert state.implementation is None and not worker.published
    assert state.publication_status == 'skipped'
    if found_by == 'failure':
        assert state.routing_status == 'error' and state.routing is None
        assert 'could not be decided' in (state.routing_error or '')
        # An agent's or provider's error is never shown: it may carry credentials.
        assert 'sk-secret' not in (state.routing_error or '')
    else:
        # The user is told which criterion and why, early and as a matter of the brief.
        assert state.routing_status == 'unobservable'
        assert state.routing['FR-2']['route'] == 'unobservable'
        assert state.routing['FR-2']['source'] == found_by
        reason = 'Route of FR-2.' if found_by == 'routing' else 'Needs a pull request.'
        assert f'FR-2: {reason}' in (state.routing_error or '')
        assert 'Rephrase' in (state.routing_error or '')
        assert state.routing_error.startswith('The test author found') == (found_by == 'tests')

    # Retrying the tests routes the criteria again first.
    worker.declined, worker.fail_routing = [], False
    await requirements_service.retry_generation(handle.id, 'tests')
    state = await delivered(env, handle.id)
    assert worker.stages.count('routing') == 2
    assert state.routing_status == 'routed' and state.routing_error is None
    assert state.baseline_status == 'reproduced' and state.publication_status == 'completed'


async def test_a_criterion_the_code_already_meets_stops_the_change_before_its_tests_run(
        env, worker, repository_selection):
    worker.routes = [{'FR-2': 'already_met'}, {}]
    handle, state = await fixed(env, repository_selection)
    # No test of it could fail before the change: nothing is written, run or pushed.
    assert worker.stages == ['routing']
    assert state.tests is None and state.baseline_status == 'skipped'
    assert state.verification_status == 'skipped' and not worker.published
    assert state.routing_status == 'already_met'
    assert state.routing['FR-2']['evidence'] == ['src/service/rooms.py:3']
    # The user is told which criterion, what the code does and where.
    assert 'FR-2: Route of FR-2. (src/service/rooms.py:3)' in (state.routing_error or '')
    # Routing again, as after a fork of the interview, goes on with the change.
    await requirements_service.retry_generation(handle.id, 'tests')
    state = await delivered(env, handle.id)
    assert state.routing_status == 'routed' and state.routing_error is None
    assert state.baseline_status == 'reproduced' and state.publication_status == 'completed'


@pytest.mark.parametrize('outcome', ['written', 'declined', 'failed'])
async def test_criteria_routed_to_a_seam_get_component_tests_written_from_their_stubs(
        env, worker, outcome, repository_selection):
    worker.routes = [{'FR-2': 'component'}]
    worker.component_declined = ['FR-2'] if outcome == 'declined' else []
    worker.fail_component_tests = outcome == 'failed'
    handle, state = await fixed(env, repository_selection)
    context, = worker.component_contexts
    assert context['routes'] == {'FR-2': {'route': 'component', 'reason': 'Route of FR-2.',
                                          'source': 'routing', 'seam': SEAM}}
    assert context['repository'] == repository_selection and context['brief']
    # The only criterion is the component tests': the contract tests' author does not run.
    assert 'tests' not in worker.stages and state.tests is None
    if outcome == 'written':
        assert state.routing_status == 'routed' and state.routing_error is None
        assert state.component_tests['added_tests'] == ADDED_COMPONENT_TESTS
        assert state.baseline_status == 'reproduced'
    else:
        # Nothing is run against the service, nothing changes it and nothing is pushed.
        assert worker.stages == ['routing', 'component-tests']
        assert state.baseline is None and state.implementation is None
        assert state.baseline_status == 'skipped' and state.verification_status == 'skipped'
        assert state.publication_status == 'skipped' and not worker.published
    if outcome == 'declined':
        assert state.routing_status == 'unobservable' and state.component_tests is None
        assert state.routing['FR-2']['source'] == 'tests'
        assert 'FR-2: Happens in no stubbed symbol.' in (state.routing_error or '')
        # The seam it was declined at is kept, and the user is pointed at the retry.
        assert state.routing['FR-2'].get('seam') == SEAM
        assert 'Retry the tests to route them again' in (state.routing_error or '')
    elif outcome == 'failed':
        assert state.component_tests is None
        assert 'component tests could not be generated' in (state.component_tests_error or '')
    if outcome == 'written':
        return

    # Retrying the tests writes them again; a routing that found a suite for each
    # criterion is kept.
    worker.component_declined, worker.fail_component_tests = [], False
    await requirements_service.retry_generation(handle.id, 'tests')
    state = await delivered(env, handle.id)
    assert worker.stages.count('routing') == (2 if outcome == 'declined' else 1)
    if outcome == 'declined':
        # The new routing is told what the author lacked, and only that one.
        assert 'declined' not in worker.routed[0]
        assert worker.routed[1]['declined'] == {'FR-2': {
            'route': 'unobservable', 'reason': 'Happens in no stubbed symbol.',
            'source': 'tests', 'seam': SEAM}}
    assert state.component_tests_error is None
    assert state.component_tests['added_tests'] == ADDED_COMPONENT_TESTS
    assert state.baseline_status == 'reproduced'


async def test_a_bugfix_proved_at_a_seam_runs_its_component_tests_red_then_green(
        env, worker, repository_selection):
    worker.routes = [{'FR-2': 'component'}]
    handle, state = await fixed(env, repository_selection)
    # Both suites run red without the fix, then the conformance check and both green with it.
    assert worker.stages == ['routing', 'component-tests', 'baseline', 'component-baseline',
                             'implementation', 'component-runner', 'component-verification']
    # The component tests ran in the runner their author built with the code as the
    # repository holds it, then in the one built with the changed code, answering for the
    # tests the change added.
    assert worker.component_runs == [(COMPONENT_IMAGE, ADDED_COMPONENT_TESTS),
                                     (CHANGED_COMPONENT_IMAGE, ADDED_COMPONENT_TESTS)]
    # The change gave the contract tests no criterion: the repository's own suite runs as
    # it is, without the fix and with it, and has to pass both times.
    assert worker.existing_runs == [(SNAPSHOT_DIR, []), (SNAPSHOT_DIR, [])]
    assert state.baseline_status == 'reproduced' and state.baseline_error is None
    assert state.component_baseline['status'] == 'failed'
    assert state.component_baseline['tracked'] == {
        case: {'tests': 1, 'failed': 1} for case in ADDED_COMPONENT_TESTS}
    assert state.verification['status'] == 'passed'
    assert state.component_verification['status'] == 'passed'
    assert state.verification_status == 'completed' and state.verification_error is None
    # The fix was written knowing the seams whose stubs it has to keep.
    implementation, = worker.implementation_contexts
    assert implementation['component_routes'] == {
        'FR-2': {'route': 'component', 'reason': 'Route of FR-2.', 'source': 'routing',
                 'seam': SEAM}}
    # The code review reads the component tests and the stubs; there are no contract
    # tests of the change's own to read.
    review, = worker.reviewed
    assert review['component_routes'] == implementation['component_routes']
    assert review['contract_tests'] is False
    # Pushed with its component tests and contract; the repository's own contract tests
    # stay as they are, as no author of the change wrote any.
    assert worker.published == [(handle.id, 'octocat/private-project')]
    assert worker.published_components == {'contract_tests': False}
    assert worker.published_kind == 'bugfix' and not worker.published_findings
    assert state.publication_status == 'completed' and state.publication_error is None
    assert state.pull_request_status == 'completed'
    # The pull request says which suite proves each criterion, and at which seam.
    change, = worker.pull_request_changes
    assert change['proofs'] == {'component': [
        {'id': 'FR-2', 'title': 'Rooms double-book', 'seam': SEAM}]}


async def test_a_seam_the_code_lacks_is_added_first_and_the_bug_reproduced_through_it(
        env, worker, repository_selection):
    worker.routes = [{'FR-2': 'component-added'}]
    handle, state = await fixed(env, repository_selection)
    # The seam is added before any test is written, and its service is the baseline's:
    # no other baseline is built.
    assert worker.stages == ['routing', 'seam', 'component-tests', 'component-baseline',
                             'implementation', 'component-runner', 'component-verification']
    assert state.seam_status == 'prepared' and state.seam_error is None
    assert state.seam['image_id'] == SEAM_IMAGE
    # Its author is told which symbols to add, and knows the criteria and their stubs.
    seam, = worker.seam_contexts
    assert seam['seam'] == {'service.rooms': ['Rooms.merged']}
    assert seam['component_routes']['FR-2']['seam'] == ADDED_SEAM
    assert seam['brief'] and seam['repository'] == repository_selection
    assert 'seam_prepared' not in seam
    # The component tests are built with the code with the seam, and the fix starts from it.
    assert worker.component_contexts[0]['seam_prepared'] is True
    implementation, = worker.implementation_contexts
    assert implementation['seam_prepared'] is True
    # The repository's own contract tests pass against the code with the seam, proving it
    # changed nothing they check, and then with the fix.
    assert worker.existing_runs == [(SNAPSHOT_DIR, []), (SNAPSHOT_DIR, [])]
    assert worker.existing_services == [SEAM_IMAGE, ORIGINAL[0]]
    assert state.baseline_status == 'reproduced' and state.baseline_error is None
    assert state.verification_status == 'completed'
    assert state.publication_status == 'completed'
    # The pull request names the symbols the change added.
    change, = worker.pull_request_changes
    assert change['proofs'] == {'component': [
        {'id': 'FR-2', 'title': 'Rooms double-book', 'seam': ADDED_SEAM}]}


async def test_a_criterion_only_a_laid_out_page_shows_gets_browser_tests_red_then_green(
        env, worker, repository_selection):
    worker.routes = [{'FR-2': 'browser'}]
    handle, state = await fixed(env, repository_selection)
    # The component author writes the browser tests, and the component runs prove them.
    assert worker.stages == ['routing', 'component-tests', 'baseline', 'component-baseline',
                             'implementation', 'component-runner', 'component-verification']
    context, = worker.component_contexts
    assert context['routes'] == {'FR-2': {'route': 'browser', 'reason': 'Route of FR-2.',
                                          'source': 'routing', 'page': PAGE}}
    assert state.routing_status == 'routed' and state.baseline_status == 'reproduced'
    assert state.verification_status == 'completed'
    # The fix and the review know the page the criterion is observed at.
    implementation, = worker.implementation_contexts
    assert implementation['component_routes'] == context['routes']
    change, = worker.pull_request_changes
    assert change['proofs'] == {'browser': [
        {'id': 'FR-2', 'title': 'Rooms double-book', 'page': PAGE}]}


async def test_an_element_the_page_lacks_is_added_first_through_the_seam_step(
        env, worker, repository_selection):
    worker.routes = [{'FR-2': 'browser-added'}]
    handle, state = await fixed(env, repository_selection)
    assert worker.stages[:3] == ['routing', 'seam', 'component-tests']
    seam, = worker.seam_contexts
    assert seam['seam'] == {'frontend/page:/': ['testid=popup']}
    assert seam['component_routes']['FR-2']['page'] == ADDED_PAGE
    assert state.seam_status == 'prepared' and state.verification_status == 'completed'


async def test_a_run_from_before_the_browser_tests_stops_at_a_browser_route(
        env, worker, repository_selection, monkeypatch):
    from temporalio import workflow
    patched = workflow.patched
    # The run's history was recorded without the patch's marker.
    monkeypatch.setattr(workflow, 'patched',
                        lambda id: False if id == 'browser-tests' else patched(id))
    worker.routes = [{'FR-2': 'browser'}]
    handle, state = await fixed(env, repository_selection)
    assert worker.stages == ['routing']
    assert state.routing_status == 'unsupported'
    assert 'FR-2' in (state.routing_error or '')
    assert state.baseline_status == 'skipped' and state.publication_status == 'skipped'


@pytest.mark.parametrize('outcome', ['failed', 'nonconforming'])
async def test_a_seam_that_cannot_be_added_stops_the_change_before_its_tests(
        env, worker, outcome, repository_selection):
    worker.routes = [{'FR-2': 'component-added'}]
    worker.fail_seam = outcome == 'failed'
    worker.seam_conformance_error = (
        'The component contract does not match the code: service.rooms.Rooms.merged is '
        'not present at runtime') if outcome == 'nonconforming' else None
    handle, state = await fixed(env, repository_selection)
    # No test is written, nothing runs and nothing is pushed.
    assert worker.stages == ['routing', 'seam']
    assert state.seam_status == 'error' and state.seam is None
    if outcome == 'failed':
        # It says which step failed, in the worker's own words.
        assert state.seam_error == (
            'The seam the acceptance criteria are observed at could not be added to the code '
            'or built. The seam agent left no Dockerfile at the root of the repository.')
    else:
        assert 'does not match its component contract' in (state.seam_error or '')
        assert 'Rooms.merged is not present at runtime' in (state.seam_error or '')
    assert state.routing_status == 'routed'
    assert state.component_tests is None and state.implementation is None
    assert state.baseline_status == 'skipped' and state.verification_status == 'skipped'
    assert state.publication_status == 'skipped' and not worker.published

    # Retrying the tests adds the seam again. A seam that could not be added keeps the
    # routing; one that does not match its contract is retried from a new routing, since
    # the same contract would fail the same way when it is what is wrong.
    worker.fail_seam, worker.seam_conformance_error = False, None
    await requirements_service.retry_generation(handle.id, 'tests')
    state = await delivered(env, handle.id)
    assert worker.stages.count('routing') == (1 if outcome == 'failed' else 2)
    assert worker.stages.count('seam') == 2
    assert state.seam_status == 'prepared' and state.seam_error is None
    assert state.baseline_status == 'reproduced'
    assert state.publication_status == 'completed'


SEAM_FINDING = {'summary': 'Rooms.merged already merges bookings.', 'target': 'implementation',
                'reason': 'The seam may not change behaviour.', 'path': 'service/rooms.py'}
TEST_FINDING = {'summary': 'refusesDoubleBooking fails on a missing fixture, not the bug.',
                'target': 'tests', 'reason': 'It fails for another reason.'}


async def test_the_seam_is_reviewed_and_corrected_before_any_test_is_written(
        env, worker, repository_selection):
    worker.routes = [{'FR-2': 'component-added'}]
    worker.stage_review_findings['seam'] = [[SEAM_FINDING], []]
    _, state = await fixed(env, repository_selection)
    # Each review runs on the seam as added, before its component tests are written.
    assert worker.stage_review_after['seam'] == [['routing', 'seam'], ['routing', 'seam', 'seam']]
    first, second = worker.stage_reviewed['seam']
    assert first['review_scope'] == 'seam' and first['seam'] == {'service.rooms': ['Rooms.merged']}
    assert 'previous_findings' not in first
    # The second round knows what the first had corrected.
    assert second['previous_findings'] == [
        {'number': 1, 'summary': SEAM_FINDING['summary'], 'target': 'implementation',
         'path': 'service/rooms.py'}]
    # The seam's author corrects the findings, adding the same symbols.
    added, corrected = worker.seam_contexts
    assert 'repair' not in added
    assert corrected['seam'] == added['seam']
    assert corrected['repair'] == {'attempt': 1, 'review': {'findings': [
        {key: value for key, value in SEAM_FINDING.items() if key != 'target'}]}}
    assert [item['findings'] for item in state.seam_reviews] == [[SEAM_FINDING], []]
    assert state.seam_status == 'prepared' and state.seam['image_id'] == SEAM_IMAGE
    assert state.baseline_status == 'reproduced' and state.publication_status == 'completed'


async def test_a_seam_whose_correction_misses_its_contract_stops_the_change(
        env, worker, repository_selection):
    worker.routes = [{'FR-2': 'component-added'}]
    worker.stage_review_findings['seam'] = [[SEAM_FINDING]]
    worker.seam_correction_conformance_error = 'service.rooms.Rooms.merged takes no argument'
    handle, state = await fixed(env, repository_selection)
    assert worker.stages == ['routing', 'seam', 'seam']
    assert state.seam_status == 'error'
    assert 'does not match its component contract' in (state.seam_error or '')
    assert state.component_tests is None and state.implementation is None
    assert state.baseline_status == 'skipped' and not worker.published

    # Retrying the tests adds the seam again, from a new routing, and reviews it again.
    worker.seam_correction_conformance_error = None
    worker.stage_review_findings['seam'] = [[]]
    await requirements_service.retry_generation(handle.id, 'tests')
    state = await delivered(env, handle.id)
    assert [item['findings'] for item in state.seam_reviews] == [[]]
    assert state.seam_status == 'prepared' and state.publication_status == 'completed'


async def test_the_regression_tests_are_reviewed_and_corrected_before_the_fix(
        env, worker, repository_selection):
    worker.stage_review_findings['regression'] = [[TEST_FINDING], []]
    _, state = await fixed(env, repository_selection)
    # Reviewed once seen failing without the fix; corrected; failing again; reviewed again.
    assert worker.stages == ['routing', 'tests', 'baseline', 'baseline-run', 'tests',
                             'baseline', 'baseline-run', 'implementation', 'verification']
    assert worker.stage_review_after['regression'] == [worker.stages[:4], worker.stages[:7]]
    first, second = worker.stage_reviewed['regression']
    assert first['review_scope'] == 'regression' and first['contract_tests'] is True
    # The reviewer sees how the added tests failed.
    assert first['baseline']['contract'][0]['name'] == 'refusesDoubleBooking'
    assert second['previous_findings'][0]['summary'] == TEST_FINDING['summary']
    # The test author is told the tests have to keep failing without the fix.
    (side, repair), = worker.repairs
    assert side == 'tests' and repair == {'attempt': 1, 'review': {
        'findings': [{key: value for key, value in TEST_FINDING.items() if key != 'target'}],
        'before_fix': True}}
    assert [item['findings'] for item in state.test_reviews] == [[TEST_FINDING], []]
    # The delivery's own review is told apart, and runs after the fix.
    assert len(worker.reviewed) == 1 and 'review_scope' not in worker.reviewed[0]
    assert state.baseline_status == 'reproduced' and state.publication_status == 'completed'


async def test_corrected_regression_tests_that_pass_without_the_fix_stop_the_change(
        env, worker, repository_selection):
    worker.stage_review_findings['regression'] = [[TEST_FINDING]]
    # Passing without the fix after the correction, and after the round that rewrites them.
    worker.baseline_results = ['reproduced'] + ['not_reproduced'] * (1 + MAX_REPRODUCE_ROUNDS)
    _, state = await fixed(env, repository_selection)
    assert state.baseline_status == 'not_reproduced'
    assert state.implementation is None and not worker.implementation_started.is_set()
    assert state.verification_status == 'skipped' and not worker.published


async def test_stage_reviews_end_after_their_round_limit_and_the_delivery_goes_on(
        env, worker, repository_selection):
    worker.stage_review_findings['regression'] = [[TEST_FINDING]]
    _, state = await fixed(env, repository_selection)
    # Every round but the last is corrected; the last one's findings go on with the fix.
    assert len(state.test_reviews) == MAX_STAGE_REVIEW_ROUNDS
    assert [side for side, _ in worker.repairs] == ['tests'] * (MAX_STAGE_REVIEW_ROUNDS - 1)
    assert state.implementation is not None and state.publication_status == 'completed'


async def test_stage_reviews_end_when_they_only_repeat_corrected_findings(
        env, worker, repository_selection):
    worker.stage_review_findings['regression'] = [[TEST_FINDING], [{**TEST_FINDING, 'repeats': 1}]]
    _, state = await fixed(env, repository_selection)
    assert len(state.test_reviews) == 2
    assert [side for side, _ in worker.repairs] == ['tests']
    assert state.publication_status == 'completed'


async def test_regression_tests_that_cannot_be_reviewed_are_not_fixed(
        env, worker, repository_selection):
    worker.fail_stage_review = True
    handle, state = await fixed(env, repository_selection)
    assert state.tests_error == 'The regression tests could not be reviewed.'
    assert state.implementation is None and not worker.published

    # Retrying the tests writes and reviews them again.
    worker.fail_stage_review = False
    await requirements_service.retry_generation(handle.id, 'tests')
    state = await delivered(env, handle.id)
    assert state.tests_error is None and len(state.test_reviews) == 1
    assert state.publication_status == 'completed'


async def test_a_baseline_through_an_added_seam_that_proves_nothing_adds_the_seam_again(
        env, worker, repository_selection):
    worker.routes = [{'FR-2': 'component-added'}]
    worker.component_added = [*ADDED_COMPONENT_TESTS, 'tests.test_rooms#test_merged_is_kept']
    # Still passing after the round that rewrites the added tests.
    worker.component_baseline_results = ['not_reproduced'] * (1 + MAX_REPRODUCE_ROUNDS) + [
        'reproduced']
    handle, state = await fixed(env, repository_selection)
    assert state.baseline_status == 'not_reproduced'
    # Said of the code with the seam, which may itself be what made the test pass.
    assert 'against the code with only the seam the change added' in (state.baseline_error or '')
    assert 'adding the seam already changed what the tests observe' in (state.baseline_error or '')
    assert state.implementation is None and not worker.published

    # Retrying the tests adds the seam again, since the seam itself may be at fault.
    await requirements_service.retry_generation(handle.id, 'tests')
    state = await delivered(env, handle.id)
    assert worker.stages.count('seam') == 2 and worker.stages.count('routing') == 1
    assert state.seam_status == 'prepared'
    assert state.baseline_status == 'reproduced'
    assert state.publication_status == 'completed'


async def test_a_bugfix_proved_by_both_suites_runs_each_at_the_baseline_and_with_the_fix(
        env, worker, repository_selection):
    worker.second_requirement = 'FR-5'
    worker.routes = [{'FR-5': 'component'}]
    _, state = await fixed(env, repository_selection)
    assert state.routing['FR-2']['route'] == 'contract'
    # The authors write side by side, each given only its criteria.
    assert sorted(worker.stages[:3]) == ['component-tests', 'routing', 'tests']
    assert list(worker.test_contexts[0]['routes']) == ['FR-2']
    assert list(worker.component_contexts[0]['routes']) == ['FR-5']
    # The fix is held to its component contract before either suite runs against it.
    assert worker.stages[3:] == ['baseline', 'baseline-run', 'component-baseline',
                                 'implementation', 'component-runner', 'verification',
                                 'component-verification']
    # The contract tests' baseline and verification answer for the tests the change added.
    assert worker.baselines == [(BASELINE_IMAGE, ORIGINAL[1], ADDED_TESTS)]
    assert worker.verified_images == [ORIGINAL] and worker.verified_tracked == [ADDED_TESTS]
    assert worker.existing_runs == []
    assert state.baseline_status == 'reproduced'
    assert worker.reviewed[0]['contract_tests'] is True
    # Both suites are pushed, and the pull request lists the criteria of each.
    assert worker.published_components == {'contract_tests': True}
    assert state.publication_status == 'completed'
    change, = worker.pull_request_changes
    assert [item['id'] for item in change['proofs']['contract']] == ['FR-2']
    assert [item['id'] for item in change['proofs']['component']] == ['FR-5']
    assert 'seam' not in change['proofs']['contract'][0]


async def test_a_repository_without_contract_tests_is_proved_by_its_component_tests_alone(
        env, worker, repository_selection):
    worker.routes = [{'FR-2': 'component'}]
    worker.repository_tests = 0
    _, state = await fixed(env, repository_selection)
    # No service runs at all: the component tests are in-process.
    assert worker.stages == ['routing', 'component-tests', 'component-baseline',
                             'implementation', 'component-runner', 'component-verification']
    assert worker.existing_runs == [] and state.baseline is None and state.verification is None
    assert state.baseline_status == 'reproduced'
    assert worker.published_components == {'contract_tests': False}
    assert state.publication_status == 'completed'


@pytest.mark.parametrize('baseline, status, error', [
    ('not_reproduced', 'not_reproduced', 'Added tests that do not fail against the service '
                                         'as the repository holds it: '
                                         f'{ADDED_COMPONENT_TESTS[0]} (1 of 1)'),
    ('skipped', 'error', 'Component tests: Tests skipped themselves in the baseline run: 1. '
                         'A test that skips itself was written for a criterion the component '
                         'tests cannot observe'),
    ('error', 'error', 'Component tests: The baseline run could not complete: The '
                       'component tests timed out or were terminated.'),
])
async def test_nothing_is_fixed_unless_the_component_tests_fail_without_the_fix(
        env, worker, baseline, status, error, repository_selection):
    worker.routes = [{'FR-2': 'component'}]
    # One that could not complete could not twice; added tests that do not fail are
    # rewritten, and do not fail again.
    worker.component_baseline_results = [baseline] * (
        1 + (baseline == 'error') + MAX_REPRODUCE_ROUNDS * (baseline == 'not_reproduced')) + [
        'reproduced']
    handle, state = await fixed(env, repository_selection)
    assert state.baseline_status == status and error in state.baseline_error
    if baseline == 'skipped':
        assert 'behaviour a seam of the code shows' in (state.baseline_error or '')
    # A run that could not complete runs once more before it is judged.
    assert worker.stages.count('component-baseline') == (
        2 if baseline == 'error' else 1 + MAX_REPRODUCE_ROUNDS * (baseline == 'not_reproduced'))
    assert state.implementation is None and 'implementation' not in worker.stages
    assert state.verification_status == 'skipped' and not worker.published

    # Retrying the tests writes them again and holds them against the baseline again.
    await requirements_service.retry_generation(handle.id, 'tests')
    state = await delivered(env, handle.id)
    assert state.baseline_status == 'reproduced' and state.baseline_error is None
    assert state.component_verification['status'] == 'passed'


async def test_component_tests_that_hang_in_the_baseline_are_sent_back_to_be_bounded(
        env, worker, repository_selection):
    worker.routes = [{'FR-2': 'component'}]
    worker.component_baseline_results = ['hung', 'reproduced']
    _, state = await fixed(env, repository_selection)
    # Only the hung tests go back to the component tests' author, then the baseline again.
    (side, repair), = worker.repairs
    assert side == 'component-tests' and repair['bound'] is True
    assert [item['name'] for item in repair['broken_tests']] == [
        ADDED_COMPONENT_TESTS[0].rpartition('#')[2]]
    assert 'per-test time limit' in repair['instructions']
    assert worker.stages.count('component-baseline') == 2
    assert state.baseline_status == 'reproduced' and state.baseline_error is None
    assert state.component_verification['status'] == 'passed'


async def test_component_tests_that_keep_hanging_stop_the_delivery(
        env, worker, repository_selection):
    worker.routes = [{'FR-2': 'component'}]
    worker.component_baseline_results = ['hung']
    _, state = await fixed(env, repository_selection)
    assert [side for side, _ in worker.repairs] == ['component-tests'] * MAX_BOUND_ROUNDS
    assert worker.stages.count('component-baseline') == MAX_BOUND_ROUNDS + 1
    assert state.baseline_status == 'error' and (
        'Component tests: Tests the runner stopped at its per-test time limit in the '
        f'baseline run: {ADDED_COMPONENT_TESTS[0]} (1)') in (state.baseline_error or '')
    assert 'implementation' not in worker.stages and not worker.published


async def test_a_change_with_component_tests_is_not_green_while_one_of_its_tests_skips(
        env, worker, repository_selection):
    worker.second_requirement = 'FR-5'
    worker.routes = [{'FR-5': 'component'}]
    worker.component_results = ['skipped']
    _, state = await fixed(env, repository_selection)
    assert state.baseline_status == 'reproduced' and state.verification_status == 'completed'
    assert 'Component tests: Tests skipped in the run against the changed service: 1' in (
        state.verification_error or '')
    # A skip is no failure to diagnose: nothing is repaired, reviewed or pushed.
    assert worker.diagnosed == [] and worker.repairs == [] and worker.reviewed == []
    assert state.publication_status == 'skipped' and state.publication_error is None


@pytest.mark.parametrize('failed, diagnosis, repaired', [
    # A component test fails, and the diagnosis blames the fix.
    ('component', 'implementation', 'implementation'),
    # It blames the component test: only that suite's author corrects it.
    ('component', 'tests:component', 'component-tests'),
    # A contract test fails, and the diagnosis blames it.
    ('contract', 'tests:contract', 'tests'),
])
async def test_a_change_with_component_tests_is_diagnosed_and_repaired_on_both_suites(
        env, worker, failed, diagnosis, repaired, repository_selection):
    worker.second_requirement = 'FR-5'
    worker.routes = [{'FR-5': 'component'}]
    worker.diagnoses = [diagnosis]
    if failed == 'component':
        worker.component_results = ['failed', 'passed']
    else:
        worker.verification_results = ['failed', 'passed']
    _, state = await fixed(env, repository_selection)
    # The diagnosis saw both suites' runs, and which contract tests ran.
    context, = worker.diagnosed
    assert context['component_verification']['status'] == (
        'failed' if failed == 'component' else 'passed')
    assert context['verification']['status'] == ('failed' if failed == 'contract' else 'passed')
    assert context['contract_suite'] == 'tests' and context['component_routes']['FR-5']
    (side, repair), = worker.repairs
    assert side == repaired
    round_, = state.repairs
    assert round_['target'] == diagnosis.partition(':')[0]
    assert round_.get('suite') == (diagnosis.partition(':')[2] or None)
    if repaired == 'implementation':
        # The fix sees the failing tests of both suites, never their sources.
        assert repair['test_failures'][0]['class_name'] == 'tests.test_rooms'
        assert 'broken_tests' not in repair
    else:
        assert repair['broken_tests'] == [BROKEN_TEST]
        # Repaired tests are shown to fail without the fix once more.
        assert worker.stages.count('component-baseline') == 2
    # Each author ran once more at most: the other suite's never did.
    assert worker.stages.count('component-tests') == 1 + (repaired == 'component-tests')
    assert worker.stages.count('tests') == 1 + (repaired == 'tests')
    assert worker.stages.count('component-runner') == 2
    assert state.verification_status == 'completed' and state.verification_error is None
    assert state.component_verification['status'] == 'passed'
    assert len(worker.reviewed) == 1
    assert state.publication_status == 'completed' and worker.published_components


async def test_component_tests_that_keep_failing_end_the_repairs(env, worker,
                                                                 repository_selection):
    worker.routes = [{'FR-2': 'component'}]
    worker.component_results = ['failed']
    _, state = await fixed(env, repository_selection)
    assert len(state.repairs) == 3 and state.verification_status == 'completed'
    assert state.verification_error == (
        'Tests still fail after 3 automatic repair rounds. The same failures remained after '
        '3 rounds of fixes in a row.')
    # The contract tests are the repository's own, which no author of this change wrote.
    assert worker.diagnosed[0]['contract_suite'] == 'repository-tests'
    assert worker.reviewed == [] and not worker.published
    assert state.publication_error is None


async def test_review_findings_go_to_the_suite_they_are_about(env, worker, repository_selection):
    worker.second_requirement = 'FR-5'
    worker.routes = [{'FR-5': 'component'}]
    component = {'summary': 'The test fakes the seam.', 'target': 'tests', 'reason': 'R',
                 'path': 'component-tests/tests/test_rooms.py'}
    stub = {'summary': 'The docstring names a private helper.', 'target': 'both',
            'reason': 'R', 'path': 'contracts/components/app/rooms.pyi'}
    worker.review_findings = [[component, stub], []]
    _, state = await fixed(env, repository_selection)
    # The component tests' author alone corrects both: its tests, and the docstring of the
    # stub the change added. The corrected tests are shown to fail without the fix again.
    (side, repair), = worker.repairs
    assert side == 'component-tests'
    assert repair['review']['findings'] == [
        {key: value for key, value in item.items() if key != 'target'}
        for item in (component, stub)]
    assert worker.stages.count('tests') == 1 and worker.stages.count('implementation') == 1
    assert worker.stages.count('component-baseline') == 2
    assert len(worker.reviewed) == 2 and state.verification_status == 'completed'
    assert state.publication_status == 'completed' and state.publication_error is None
    assert worker.published_findings == [] and not state.open_findings
    assert worker.published_components == {'contract_tests': True}


async def test_instructions_about_a_pushed_component_change_go_to_every_author(
        env, worker, repository_selection):
    worker.second_requirement = 'FR-5'
    worker.routes = [{'FR-5': 'component'}]
    stub = {'summary': 'The docstring names a private helper.', 'target': 'both',
            'reason': 'R', 'path': 'contracts/components/app/rooms.pyi'}
    # Its corrections never settle it: the component tests' author corrects it twice, then
    # it is left open for the user.
    again = {**stub, 'repeats': 1}
    worker.review_findings = [[stub], [again], [again], []]
    handle, state = await fixed(env, repository_selection)
    assert state.verification_status == 'findings_open' and state.open_findings
    assert len(worker.published) == 1 and state.publication['branch']
    assert [side for side, _ in worker.repairs] == ['component-tests', 'component-tests']
    baselines = worker.stages.count('component-baseline')
    verifications = worker.stages.count('component-verification')

    await delivery_service.instruct_findings(handle.id, 'Describe what close does instead.')
    state = await delivered(env, handle.id)
    # The fix and both suites' authors carry the instructions out; the corrected tests
    # are shown to fail without the fix again, then verified, reviewed and pushed again.
    instructed = worker.repairs[2:]
    assert sorted(side for side, _ in instructed) == [
        'component-tests', 'implementation', 'tests']
    assert all(repair['review']['instructions'] == 'Describe what close does instead.'
               for _, repair in instructed)
    assert worker.stages.count('component-baseline') == baselines + 1
    assert worker.stages.count('component-verification') == verifications + 1
    assert state.verification_status == 'completed' and not state.open_findings
    assert len(worker.published) == 2 and worker.published_findings == []
    assert worker.published_components == {'contract_tests': True}


async def test_a_fix_that_breaks_its_component_contract_is_written_again(
        env, worker, repository_selection):
    worker.second_requirement = 'FR-5'
    worker.routes = [{'FR-5': 'component'}]
    worker.conformance_error = ('The component contract does not match the code: stubtest: '
                                'app.rooms.Rooms.close is inconsistent')
    handle, state = await fixed(env, repository_selection)
    assert state.baseline_status == 'reproduced'
    # The fix is at fault: nothing is run against it, and its stage is the one retried.
    assert state.implementation_error.startswith(worker.conformance_error)
    assert 'Retry the implementation' in (state.implementation_error or '')
    assert state.verification_status == 'skipped' and state.verification_error is None
    assert state.verification is None and state.component_verification is None
    assert worker.stages[-2:] == ['implementation', 'component-runner']
    assert not worker.published
    with pytest.raises(sessions.SessionBusy):
        await requirements_service.retry_generation(handle.id, 'tests')

    worker.conformance_error = None
    await requirements_service.retry_generation(handle.id, 'server')
    state = await delivered(env, handle.id)
    # The fix is written again and verified, without new tests or a new baseline.
    assert worker.stages.count('implementation') == 2
    assert worker.stages.count('component-baseline') == 1
    assert state.implementation_error is None
    assert state.component_verification['status'] == 'passed'
    assert state.publication_status == 'completed' and len(worker.published) == 1


async def test_more_component_tests_than_a_baseline_tracks_are_not_judged_in_part(
        env, worker, repository_selection):
    worker.routes = [{'FR-2': 'component'}]
    worker.component_added = [f'tests.test_rooms#test_{index}' for index in range(1001)]
    _, state = await fixed(env, repository_selection)
    assert state.baseline_status == 'error'
    assert 'added 1001 tests, more than one baseline run reports on singly (1000)' in (
        state.baseline_error or '')
    # Nothing is run: a baseline of some of them would not prove the rest.
    assert worker.component_runs == [] and 'baseline' not in worker.stages
    assert state.implementation is None and not worker.published


@pytest.mark.parametrize('outcome', ['skipped', 'error'])
async def test_bugfix_is_not_published_until_every_test_is_seen_to_pass(env, worker, outcome, repository_selection):
    # Red on the unchanged service, then skipped rather than green on the changed one,
    # or a run that could not complete at all, nor when it ran once more.
    worker.verification_results = [outcome, *([outcome] if outcome == 'error' else []), 'passed']
    handle, state = await fixed(env, repository_selection)
    assert state.baseline_status == 'reproduced'
    if outcome == 'skipped':
        assert state.verification['status'] == 'passed'
        assert 'Tests skipped in the run against the changed service: 1' in (state.verification_error or '')
    else:
        assert state.verification['status'] == 'error' and state.verification_error is None
    assert state.publication_status == 'skipped' and not worker.published
    # The run answers for the tests the change added.
    assert worker.verified_tracked == [ADDED_TESTS] * (2 if outcome == 'error' else 1)

    await requirements_service.retry_generation(handle.id, 'tests')
    state = await delivered(env, handle.id)
    assert state.verification_error is None and state.publication_status == 'completed'


@pytest.mark.parametrize('still_red', [True, False])
async def test_repaired_tests_of_a_bugfix_must_still_fail_without_the_fix(env, worker, still_red, repository_selection):
    worker.verification_results = ['failed', 'passed']
    worker.diagnoses = ['tests']
    worker.baseline_results = ['reproduced', 'reproduced' if still_red else 'not_reproduced']
    # The repair corrects a repository test the fix made wrong: it fails without the fix too.
    worker.corrected_tests = ['com.example.RoomsTest#lists']
    _, state = await fixed(env, repository_selection)
    assert [stage for stage, _ in worker.repairs] == ['tests']
    assert [tracked for _, _, tracked in worker.baselines] == [
        ADDED_TESTS, [*ADDED_TESTS, *worker.corrected_tests]]
    # The repairing author gets the brief its tests are for.
    assert worker.diagnosed[0]['brief']['requirements_document'] == '# Brief'
    assert [tests for _, tests, _ in worker.baselines] == [ORIGINAL[1], REPAIRED[1]]
    if still_red:
        # Only the added tests have to fail there; the corrected one is not held against it.
        assert state.baseline_status == 'reproduced'
        assert state.verification['status'] == 'passed' and worker.published
        return
    # Added tests weakened until they pass without the fix prove nothing about it.
    assert state.baseline_status == 'not_reproduced'
    assert len(worker.verified_images) == 1 and state.verification['status'] == 'failed'
    assert state.publication_status == 'skipped' and not worker.published


async def test_bugfix_ends_the_requirements_its_interview_retired(env, worker, repository_selection):
    # The interviewer names a requirement of the contract and one that is not in it.
    worker.retired = [{**PUBLISHED[0], "title": "As the model remembers it"},
                      {**PUBLISHED[0], "id": "FR-9"}]
    handle, state = await fixed(env, repository_selection)
    added = (await handle.query(RequirementsWorkflow.get_state)).requirements
    # Both authors are told what ends, as the contract states it, and it leaves the
    # contract with the publication.
    assert state.tests["context"]["brief"]["retired"] == PUBLISHED
    assert worker.documented_retired == PUBLISHED
    assert worker.contract["requirements"] == added
    assert worker.contract["requirements_document"] == render_requirements_markdown(added, "A hotel.")


async def maintained(env, worker, repository) -> tuple[Any, DeliveryProgress]:
    """The outcome of delivering a finalized maintenance session."""
    worker.kind = "maintenance"
    return await fixed(env, repository)


async def test_maintenance_keeps_the_repository_green_without_tests_of_its_own(
        env, worker, repository_selection):
    worker.checks_results = ['passed']
    handle, state = await maintained(env, worker, repository_selection)
    # Nothing new can fail before a change that keeps the service's behaviour: no routing,
    # no tests of its own and no baseline, only its author.
    assert FakeCodegenWorkflow.languages == [] and state.code is None
    assert worker.stages == ['implementation']
    assert state.routing_status == 'not_applicable' and state.routing is None
    assert state.baseline_status == 'not_applicable' and state.tests is None
    # The repository's own contract tests, as it holds them, run against the change,
    # and then its checks.
    assert worker.existing_runs == [(SNAPSHOT_DIR, [])]
    assert worker.existing_services == [ORIGINAL[0]]
    assert worker.checks_runs == ['passed']
    assert state.verification['status'] == 'passed' and state.verification_error is None
    # The author is told the task keeps the service's behaviour; so is the review, which
    # has no contract tests of the delivery's own to read.
    brief = {"requirements": (await handle.query(RequirementsWorkflow.get_state)).requirements,
             "requirements_document": "# Brief", "retired": [], "concerns": "code"}
    assert state.implementation["context"] == {
        "requirements": CONTRACT["requirements"], "api_design": API, "language": "java",
        "requirements_document": CONTRACT["requirements_document"], "brief": brief,
        "repository": repository_selection, "maintenance": True,
    }
    assert worker.reviewed[0]["maintenance"] is True
    assert worker.reviewed[0]["contract_tests"] is False
    # Its requirements are about the repository, not the service: they are neither
    # numbered after the contract's nor added to it.
    assert [item["id"] for item in brief["requirements"]] == ["FR-1"]
    assert worker.contract["requirements"] == PUBLISHED
    assert state.publication_status == 'completed' and worker.published_kind == "maintenance"
    assert worker.published == [(handle.id, repository_selection["full_name"])]


async def test_maintenance_of_the_tests_alone_runs_only_their_author_and_the_checks(
        env, worker, repository_selection):
    worker.concerns = 'tests'
    # The checks fail on a test the author wrote: the analysis is told only that author
    # may fix it, and whatever it says, the code is never sent back.
    worker.checks_results = ['failed', 'passed']
    worker.analysis_targets = ['implementation']
    handle, state = await maintained(env, worker, repository_selection)
    assert worker.stages == ['unit-tests', 'unit-tests']
    assert worker.unit_test_contexts[0]['brief']['concerns'] == 'tests'
    assert 'repair' not in worker.unit_test_contexts[0]
    assert worker.analysed_authors == [['unit_tests']]
    assert [side for side, _ in worker.repairs] == ['unit_tests']
    assert [item['target'] for item in state.repairs] == ['unit_tests']
    # The code is the repository's: its contract tests are not run again.
    assert worker.existing_runs == [] and state.verification is None
    assert state.checks['status'] == 'passed' and state.verification_error is None
    assert state.implementation is None and state.unit_tests['changed']
    assert state.publication_status == 'completed' and worker.published_kind == 'maintenance'


async def test_maintenance_of_the_code_and_the_tests_runs_both_authors_in_turn(
        env, worker, repository_selection):
    worker.concerns = 'both'
    worker.checks_results = ['passed']
    handle, state = await maintained(env, worker, repository_selection)
    # The unit tests' author goes second, with stubs of the code as its author changed it.
    assert worker.stages == ['implementation', 'unit-tests']
    assert worker.existing_runs == [(SNAPSHOT_DIR, [])]
    assert state.verification['status'] == 'passed'
    assert state.publication_status == 'completed'


async def test_a_retried_code_stage_of_maintenance_goes_on_with_its_unit_tests(
        env, worker, repository_selection):
    worker.concerns = 'both'
    worker.checks_results = ['passed']
    worker.fail_implementation = True
    handle, state = await maintained(env, worker, repository_selection)
    # The code stage failed: the unit tests, written from its stubs, were never started.
    assert worker.stages == ['implementation']
    assert state.implementation_error and state.publication_status == 'skipped'
    worker.fail_implementation = False
    await requirements_service.retry_generation(handle.id, 'server')
    state = await delivered(env, handle.id)
    assert worker.stages == ['implementation', 'implementation', 'unit-tests']
    assert state.verification['status'] == 'passed'
    assert state.publication_status == 'completed'


async def test_maintenance_that_breaks_the_repository_contract_tests_goes_back_to_its_author(
        env, worker, repository_selection):
    worker.repository_suite_results = ['failed', 'passed']
    worker.checks_results = ['passed']
    handle, state = await maintained(env, worker, repository_selection)
    # They passed before the change, so the change is at fault: no diagnosis, and no
    # test author to send them to.
    assert [side for side, _ in worker.repairs] == ['implementation']
    repair = worker.repairs[0][1]
    assert "no author of this delivery may change" in repair['instructions']
    assert repair['test_failures'][0]['name'] == 'lists'
    assert [item['target'] for item in state.repairs] == ['implementation']
    assert worker.existing_services == [ORIGINAL[0], REPAIRED[0]]
    assert state.verification['status'] == 'passed'
    assert state.publication_status == 'completed'


async def test_maintenance_review_findings_go_to_the_author_of_what_they_are_about(
        env, worker, repository_selection):
    worker.concerns = 'both'
    worker.checks_results = ['passed']
    worker.review_findings = [[
        {'summary': 'The added test asserts nothing.', 'path': 'unit-tests/tests/test_rooms.py',
         'target': 'unit_tests', 'reason': 'A weak test.'},
        # No contract tests of the delivery's own: a finding for them is the code's.
        {'summary': 'The refactoring leaks a handle.', 'path': 'service/app/rooms.py',
         'target': 'tests', 'reason': 'A leak.'}], []]
    handle, state = await maintained(env, worker, repository_selection)
    assert sorted(side for side, _ in worker.repairs) == ['implementation', 'unit_tests']
    by_side = dict(worker.repairs)
    assert [item['summary'] for item in by_side['unit_tests']['review']['findings']] == [
        'The added test asserts nothing.']
    assert [item['summary'] for item in by_side['implementation']['review']['findings']] == [
        'The refactoring leaks a handle.']
    assert [item['target'] for item in state.reviews[0]['findings']] == [
        'unit_tests', 'implementation']
    assert 'tests' not in worker.stages
    assert state.publication_status == 'completed'


@pytest.mark.parametrize('repository_tests', [0, 3])
async def test_maintenance_nothing_verified_is_not_pushed_and_its_author_is_retried(
        env, worker, repository_tests, repository_selection):
    # Checks that could not run: the contract tests, if any, cannot see a change to the
    # repository's own tests, so nothing that could was seen green.
    worker.repository_tests = repository_tests
    worker.checks_results = ['error']
    handle, state = await maintained(env, worker, repository_selection)
    assert len(worker.existing_runs) == int(bool(repository_tests))
    assert 'The change was not verified: its checks could not run' in state.verification_error
    assert state.publication_status == 'skipped' and not worker.published

    # There are no tests of its own to write again: its author makes the change again.
    with pytest.raises(sessions.SessionBusy):
        await requirements_service.retry_generation(handle.id, 'tests')
    worker.checks_results = ['passed']
    await requirements_service.retry_generation(handle.id, 'server')
    state = await delivered(env, handle.id)
    assert worker.stages == ['implementation', 'implementation']
    assert state.verification_error is None and state.publication_status == 'completed'


async def test_maintenance_of_a_repository_without_a_checks_script_rests_on_its_contract_tests(
        env, worker, repository_selection):
    worker.checks_results = ['missing']
    handle, state = await maintained(env, worker, repository_selection)
    assert state.verification['status'] == 'passed' and state.verification_error is None
    assert state.publication_status == 'completed'


@pytest.mark.parametrize("still_passing, not_run, refused", [
    ([], [], None),
    # A rewritten test that was not seen to fail as it was is not shown to be unsupported.
    ([], ["com.example.RoomsTest#books"], "did not run, as they were, against the changed "
                                          "service: com.example.RoomsTest#books (1)"),
])
async def test_api_change_keeps_the_repository_tests_its_service_still_passes(env, worker, still_passing, not_run, refused, repository_selection):
    rewritten = ["com.example.RoomsTest#lists", "com.example.RoomsTest#books"]
    worker.rewritten_tests, worker.still_passing, worker.not_run = rewritten, still_passing, not_run
    session_id = await deliver(env, repository_selection, kind="api_change")
    state = await delivered(env, session_id)
    assert worker.snapshots == [[]]
    # Each rewritten test was run as the repository held it, against the changed service.
    assert worker.existing_runs == [("repository-tests", rewritten)]
    assert state.verification["status"] == "passed"
    if not refused:
        assert state.verification_error is None and state.publication_status == "completed"
        return
    assert refused in state.verification_error
    assert state.publication_status == "skipped" and not worker.published
    # The way on is a new suite, judged the same way.
    worker.still_passing = worker.not_run = []
    await delivery_service.retry(session_id, "tests")
    assert (await delivered(env, session_id)).publication_status == "completed"


class IgnoresRestore(FakeActivities):
    """A test author that keeps the repository's tests it rewrote, whatever it is told."""

    @property
    def rewritten_tests(self) -> list[str]:
        return self.__dict__['rewritten_tests']

    @rewritten_tests.setter
    def rewritten_tests(self, value: list[str]) -> None:
        pass


LISTS, BOOKS = "com.example.RoomsTest#lists", "com.example.RoomsTest#books"
KEPT = "still passes were changed or removed: com.example.RoomsTest#lists (1)"


async def test_api_change_has_the_repository_tests_its_service_still_passes_put_back(env, worker, repository_selection):
    worker.rewritten_tests, worker.still_passing = [LISTS, BOOKS], [LISTS]
    state = await delivered(env, await deliver(env, repository_selection, kind="api_change"))
    # The test author is told which test the changed service still passes and puts it
    # back as the repository holds it; only the other rewritten test is run again.
    assert [stage for stage, _ in worker.repairs] == ["tests"]
    review = worker.repairs[0][1]["review"]
    assert review["restore"] == [LISTS] and LISTS in review["findings"][0]["summary"]
    # The author of the first suite had nothing to keep; every later one keeps it.
    assert "keep" not in worker.test_contexts[0]
    assert worker.test_contexts[-1]["keep"] == [LISTS]
    assert worker.existing_runs == [("repository-tests", [LISTS, BOOKS]),
                                    ("repository-tests", [BOOKS])]
    # The restored suite goes on to the code review and is published.
    assert len(state.reviews) == 1 and state.verification_error is None
    assert state.verification_status == "completed" and state.publication_status == "completed"


async def test_a_kept_test_a_review_finding_names_may_be_rewritten(env, worker, repository_selection):
    worker.rewritten_tests, worker.still_passing = [LISTS, BOOKS], [LISTS]
    # The test the changed service still passes was put back; the review then finds it
    # asserting what the contract no longer says, which it passed only by never asserting.
    wrong = {'summary': 'RoomsTest#lists still expects rooms in insertion order; when the '
                        'listing is empty its assertions never run.',
             'target': 'tests', 'reason': 'Only the test is wrong.',
             'path': 'tests/src/test/java/com/example/RoomsTest.java'}
    # The review that starts beside the first checks, before the restore, finds it too.
    worker.review_findings = [[wrong], [wrong], []]
    state = await delivered(env, await deliver(env, repository_selection, kind="api_change"))
    # Its author may now change it, told why, and it is not proved unsupported again.
    corrected = worker.test_contexts[-1]
    assert corrected['repair']['review']['findings'][0]['summary'] == wrong['summary']
    assert corrected['released'] == [LISTS] and 'keep' not in corrected
    assert worker.existing_runs[-1] == ("repository-tests", [BOOKS])
    assert state.verification_error is None and state.verification_status == "completed"
    assert state.publication_status == "completed"


async def test_a_suite_still_keeping_tests_after_the_restore_rounds_is_retried_with_the_restore(env, worker, repository_selection, monkeypatch):
    worker.rewritten_tests, worker.still_passing = [LISTS, BOOKS], [LISTS]
    worker.__class__ = IgnoresRestore
    session_id = await deliver(env, repository_selection, kind="api_change")
    state = await delivered(env, session_id)
    # Two restore rounds, each verified again, and the suite still rewrites the test.
    assert [stage for stage, _ in worker.repairs] == ["tests", "tests"]
    assert len(worker.existing_runs) == 3 and KEPT in (state.verification_error or '')
    assert state.publication_status == "skipped" and not worker.published and not state.reviews

    worker.__class__ = FakeActivities
    finished = delivery_service._finished

    async def recorded_nothing_kept(*args):
        # As a delivery from before the kept tests were recorded.
        result = await finished(*args)
        result.state.kept_tests = []
        return result

    monkeypatch.setattr(delivery_service, "_finished", recorded_nothing_kept)
    await delivery_service.retry(session_id, "tests")
    state = await delivered(env, session_id)
    # The retried author is not started blind: it gets the reason and what to put back.
    retried = worker.test_contexts[-1]["repair"]["review"]
    assert retried["restore"] == [LISTS] and LISTS in retried["findings"][0]["summary"]
    assert worker.test_contexts[-1]["keep"] == [LISTS]
    assert worker.existing_runs[-1] == ("repository-tests", [BOOKS])
    assert state.verification_error is None and state.publication_status == "completed"


async def test_api_change_is_not_published_with_a_test_that_did_not_run(env, worker, repository_selection):
    worker.verification_result = "skipped"
    state = await delivered(env, await deliver(env, repository_selection, kind="api_change"))
    assert "Tests skipped" in (state.verification_error or '')
    assert state.publication_status == "skipped" and not worker.published


async def test_nothing_is_authored_when_the_repository_tests_cannot_be_recorded(env, worker, repository_selection):
    worker.fail_snapshot = True
    session_id = await deliver(env, repository_selection)
    state = await delivered(env, session_id)
    assert state.code_error.startswith("The repository's tests could not be recorded.")
    assert not worker.stages and FakeCodegenWorkflow.languages == []
    assert state.verification_status == "skipped" and state.publication_status == "skipped"
    worker.fail_snapshot = False
    await delivery_service.retry(session_id, "server")
    assert (await delivered(env, session_id)).publication_status == "completed"


async def test_documentation_is_written_alone_and_pushed_as_unverified(env, worker, repository_selection):
    worker.kind = "docs"
    worker.fail_documentation = True
    handle, state = await fixed(env, repository_selection)
    # Without documentation there is nothing to push.
    assert state.documentation_error and state.verification_status == "skipped"
    assert state.publication_status == "skipped" and not worker.published_documentation
    with pytest.raises(sessions.SessionBusy):
        await requirements_service.retry_generation(handle.id, "tests")

    worker.fail_documentation = False
    await requirements_service.retry_generation(handle.id, "documentation")
    state = await delivered(env, handle.id)
    # One author and nothing else: no code, no tests, no service image, no test run.
    assert worker.stages == ["documentation", "documentation"] and not worker.snapshots
    assert FakeCodegenWorkflow.languages == [] and state.baseline_status == "not_applicable"
    assert state.documentation_error is None
    assert state.documentation["changed_files"] == ["README.md"]
    # It works from the repository's contract and the interview's brief, whose
    # requirements keep their IDs: they do not join the contract.
    brief = {"requirements": (await handle.query(RequirementsWorkflow.get_state)).requirements,
             "requirements_document": "# Brief", "retired": []}
    assert [item["id"] for item in brief["requirements"]] == ["FR-1"]
    assert state.documentation["context"] == {
        "requirements": CONTRACT["requirements"], "api_design": API, "language": "java",
        "requirements_document": CONTRACT["requirements_document"], "brief": brief,
        "repository": repository_selection,
    }
    # Nothing checks documentation yet, and the result says so instead of passing.
    assert state.verification_status == "completed"
    assert state.verification["status"] == "not_implemented"
    # It is pushed all the same, marked as unverified, and the contract is left alone.
    assert state.publication_status == "completed" and state.publication["verified"] is False
    assert worker.published_documentation == [(handle.id, repository_selection["full_name"], False)]
    assert not worker.published

    response = await requirements_service.get_session(handle.id)
    assert response["delivery"]["publication"]["verified"] is False
    # A documentation task has no architecture, nor the API design that follows it.
    assert response["architecture_session_id"] is None


@pytest.mark.parametrize("kind", ["bugfix", "api_change", "docs"])
async def test_change_needs_a_repository_this_pipeline_published(env, worker, kind, repository_selection):
    worker.has_contract = False
    worker.kind = kind
    handle = await specify_bugfix(env, repository_selection)
    try:
        await handle.execute_update(RequirementsWorkflow.finalize)
        state = await handle.query(RequirementsWorkflow.get_state)
        # The user is told why, and can still change the kind of task.
        assert state.status == "interviewing" and state.error == NO_CONTRACT
        assert state.document is None and not worker.stages
        assert (await requirements_service.get_session(handle.id))["delivery"] is None
    finally:
        await handle.terminate()


async def test_a_session_blocked_on_its_contract_goes_on_from_the_latest_commit(env, worker, repository_selection):
    worker.has_contract = False
    worker.kind = "docs"
    handle = await specify_bugfix(env, repository_selection)
    await handle.execute_update(RequirementsWorkflow.finalize)
    assert (await handle.query(RequirementsWorkflow.get_state)).error == NO_CONTRACT

    # A failed update keeps the working copy the session had, and says so.
    worker.fail_checkout = True
    await requirements_service.update_checkout(handle.id)
    state = await wait_until(handle, lambda state: state.status == "interviewing")
    assert state.checkout == {"commit": "1" * 40} and "checked out again" in (state.error or '')

    worker.fail_checkout = False
    await requirements_service.update_checkout(handle.id)
    state = await wait_until(handle, lambda state: state.checkout["commit"] == "2" * 40)
    assert state.status == "interviewing" and state.error is None
    await handle.execute_update(RequirementsWorkflow.finalize)
    state = await handle.query(RequirementsWorkflow.get_state)
    assert state.status == "completed" and state.contract_commit == "2" * 40
    await delivered(env, handle.id)
    # Nothing can change what a finished session was finalized against.
    with pytest.raises(sessions.SessionBusy):
        await requirements_service.update_checkout(handle.id)


async def test_api_change_keeps_the_contract_for_its_design_and_delivers_nothing(env, worker, repository_selection):
    worker.kind = "api_change"
    handle = await specify_bugfix(env, repository_selection)
    await handle.execute_update(RequirementsWorkflow.finalize)
    state = await handle.query(RequirementsWorkflow.get_state)
    assert state.status == "completed" and state.document == DOCUMENT
    # The design starts from this contract, and the change's requirements join it.
    assert state.contract == CONTRACT
    # The commit it was read at lets the design notice a branch that moved since.
    assert state.contract_commit == state.checkout["commit"] == "1" * 40
    assert [item["id"] for item in state.requirements] == ["FR-2"]
    assert worker.documented == state.requirements
    # The API design delivers the task, not this session.
    assert not worker.stages
    assert (await requirements_service.get_session(handle.id))["delivery"] is None
    with pytest.raises(sessions.SessionBusy):
        await requirements_service.retry_generation(handle.id, "tests")


async def test_generation_retry_http_validation(env, worker, repository_selection):
    app = FastAPI()
    app.include_router(router, prefix='/api')
    handle = await specify_bugfix(env, repository_selection)
    path = f'/api/requirements/sessions/{handle.id}/generation/retry'
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as http:
            assert (await http.post(path, json={'stage': 'verification'})).status_code == 422
            # Nothing has been delivered yet.
            assert (await http.post(path, json={'stage': 'tests'})).status_code == 409
    finally:
        await handle.terminate()


async def test_agent_questions_wait_for_the_users_answers(env, worker):
    question = {"question": "Which database?", "options": ["Postgres", "MySQL"]}
    worker.implementation_questions = [question]
    session_id = await deliver(env)
    for _ in range(200):
        progress = await delivery_service.get_progress(session_id)
        if progress and progress.agent_questions:
            break
        await asyncio.sleep(0.05)
    asked, = progress.agent_questions
    assert asked["stage"] == "implementation" and asked["questions"] == [question]
    assert progress.verification_status == "waiting"

    # Answers reach only the agent that asked, and only when they answer every question.
    with pytest.raises(sessions.SessionBusy):
        await delivery_service.answer(session_id, "implementation-other", ["Postgres"])
    # The time-skipping server reports a rejected update only to its caller's result.
    agent = env.client.get_workflow_handle(asked["workflow_id"])
    with pytest.raises(WorkflowUpdateFailedError):
        await agent.execute_update("answer_questions", ["Postgres", "MySQL"])
    await delivery_service.answer(session_id, asked["workflow_id"], [" A managed Postgres "])

    progress = await delivered(env, session_id)
    assert progress.agent_questions == [] and progress.verification["status"] == "passed"
    first, resumed = worker.implementation_contexts
    assert "answers" not in first and resumed["answers"] == ["A managed Postgres"]
    assert all("answers" not in context for context in worker.test_contexts)
    # The review, run after the answer, judges the change by it as well as by the
    # requirements: what the user decided is not unrequested scope.
    review, = worker.reviewed
    assert review["user_answers"] == [{"stage": "implementation", "questions": [question],
                                       "answers": ["A managed Postgres"]}]
    with pytest.raises(sessions.SessionBusy, match="no longer open"):
        await delivery_service.answer(session_id, asked["workflow_id"], ["MySQL"])


async def test_a_task_is_one_workflow_tree_open_until_its_delivery_closes(server, live, repository_selection):
    """Requirements → architecture → API design → delivery, retries included, stay under
    one root, so no part of a task falls to the namespace's retention while another goes
    on."""
    live.kind = "new_service"
    live.fail_tests = True
    requirements = await specify_bugfix(server, repository_selection)
    await requirements.execute_update(RequirementsWorkflow.finalize)
    # The session starts the architecture itself once the document is written.
    state = await wait_until(requirements, lambda state: state.architecture_session_id)
    architecture = server.client.get_workflow_handle(state.architecture_session_id)
    assert (await architecture.describe()).parent_id == requirements.id
    for _ in range(100):
        if (await architecture.query(ArchitectureWorkflow.get_state)).status == "interviewing":
            break
        await asyncio.sleep(0.05)
    await architecture.execute_update(ArchitectureWorkflow.finalize)
    # Finalized, it hands the design on to the requirements session, whose child it is.
    design_id = (await architecture.query(ArchitectureWorkflow.get_state)).api_design_session_id
    design = server.client.get_workflow_handle(design_id)
    for _ in range(100):
        try:
            if (await design.describe()).parent_id == requirements.id:
                break
        except RPCError:
            pass
        await asyncio.sleep(0.05)
    else:
        raise AssertionError("the API design was never started under the requirements")
    for _ in range(100):
        if (await design.query(ApiDesignWorkflow.get_state)).status == "interviewing":
            break
        await asyncio.sleep(0.05)
    await design.execute_update(ApiDesignWorkflow.finalize)
    progress = await delivered(server, design.id)
    assert progress.tests_error and progress.verification_status == "skipped"

    # The retry continues the delivery as new, still the design's child.
    first_run = (await delivery(server, design.id).describe()).run_id
    live.fail_tests = False
    await delivery_service.retry(design.id, "tests")
    progress = await delivered(server, design.id)
    assert progress.tests_error is None and progress.verification["status"] == "passed"
    retried = await delivery(server, design.id).describe()
    assert retried.run_id != first_run and retried.parent_id == design.id
    for handle in (requirements, design, delivery(server, design.id)):
        assert (await handle.describe()).status == WorkflowExecutionStatus.RUNNING
    await requirements.terminate()

async def test_a_stopped_delivery_is_retried_from_the_stage_it_stopped_in(server, live, repository_selection):
    """Terminating a stuck delivery leaves its session open, the stage it was in failed."""
    live.release_tests.clear()
    handle = await specify_bugfix(server, repository_selection)
    await handle.execute_update(RequirementsWorkflow.finalize)
    await asyncio.wait_for(live.tests_started.wait(), timeout=10)
    await delivery(server, handle.id).terminate()
    progress = await delivery_service.get_progress(handle.id)
    assert progress.tests_error == STOPPED and progress.verification_status == "error"
    # Nothing after it reports itself as still to come: the page offers the retry.
    assert progress.publication_status == progress.pull_request_status == "skipped"
    assert (await handle.describe()).status == WorkflowExecutionStatus.RUNNING

    live.release_tests.set()
    await delivery_service.retry(handle.id, "tests")
    progress = await delivered(server, handle.id)
    assert progress.tests_error is None and progress.verification["status"] == "passed"
    assert (await delivery(server, handle.id).describe()).parent_id == handle.id
    await handle.terminate()
    # The root takes the whole task with it.
    for _ in range(100):
        if (await delivery(server, handle.id).describe()).status != WorkflowExecutionStatus.RUNNING:
            break
        await asyncio.sleep(0.05)
    else:
        raise AssertionError("the delivery outlived its session")


def test_a_delivery_stopped_before_its_push_offers_the_push_again():
    """Stopped between a passed verification and its push: the push is what failed."""
    spec = TaskSpec(session_id="stopped", requirements=[], requirements_document="",
                    api=API, document_id="0" * 32, kind="new_service", language="java",
                    checkout={"commit": "1" * 40})
    progress = DeliveryProgress(verification_status="completed", publication_status="waiting",
                                pull_request_status="waiting")
    progress = interrupted(DeliveryState(spec=spec, progress=progress)).progress
    assert progress.publication_error == STOPPED and progress.publication_status == "error"
    assert progress.pull_request_status == "skipped"


def delivery(env, session_id: str) -> Any:
    return env.client.get_workflow_handle(delivery_id(session_id))


async def test_only_the_first_of_answers_sent_together_resumes_the_agent():
    """Updates delivered in one workflow task are all validated before any handler runs."""
    from app.implementation.workflows import ImplementationWorkflow

    agent = ImplementationWorkflow()
    agent._questions = [{"question": "Which database?", "options": ["Postgres", "MySQL"]}]
    agent.validate_answer_questions(["Postgres"])
    agent.validate_answer_questions(["MySQL"])
    # Temporal's update decorator is typed as an unbound, synchronous method.
    await agent.answer_questions(["Postgres"])  # pyright: ignore[reportCallIssue]
    with pytest.raises(ApplicationError, match="not waiting"):
        await agent.answer_questions(["MySQL"])  # pyright: ignore[reportCallIssue]
    assert agent._answers == ["Postgres"]


async def test_histories_recorded_with_the_removed_patches_still_replay(
        env, worker, monkeypatch, repository_selection):
    """Deliveries recorded while the patches were in use hold their markers."""
    worker.routes = [{'FR-2': 'component'}]
    with legacy_patch_markers(monkeypatch):
        handle, state = await fixed(env, repository_selection)
        assert state.publication_status == 'completed'
        session = await handle.fetch_history()
        delivery = await env.client.get_workflow_handle(delivery_id(handle.id)).fetch_history()
        change = await deliver(env, repository_selection, kind="api_change")
        assert (await delivered(env, change)).publication_status == 'completed'
        changed = await env.client.get_workflow_handle(delivery_id(change)).fetch_history()
    # Every patch either delivery took, as the code with the patches recorded it.
    assert patch_ids(delivery) >= {
        'delivery-waits', 'routing', 'component-tests', 'component-runs', 'component-repairs',
        'component-pushes', 'pull-request', 'pull-request-text'}
    assert patch_ids(changed) >= {'delivery-waits', 'restore-kept-tests',
                                  'pull-request', 'pull-request-text'}
    await Replayer(workflows=[RequirementsWorkflow]).replay_workflow(session)
    for history in (delivery, changed):
        await Replayer(workflows=[DeliveryWorkflow]).replay_workflow(history)


PUSHED = "2" * 40
JOB_URL = "https://github.com/octocat/private-project/actions/runs/1/job/7"
FAILED_CI = {"status": "failed", "checks": [
    {"id": 7, "name": "Backend tests", "status": "completed", "conclusion": "failure",
     "url": JOB_URL, "app": "github-actions", "summary": None, "text": None}]}
PASSED_CI = {"status": "passed", "checks": [
    {**FAILED_CI["checks"][0], "conclusion": "success"}]}


async def ci_delivery(env, worker, repository) -> str:
    """Start a delivery whose CI the worker answers; other tests' deliveries, still
    waiting on the shared server, have no checks."""
    session_id = f"api-design-session-{uuid.uuid4().hex}"
    worker.ci_delivery = delivery_id(session_id)
    return await deliver(env, repository, session_id=session_id)


async def delivery_until(env, session_id: str, condition, what: str) -> DeliveryState:
    """The delivery's state once `condition` holds of it, across its runs."""
    handle = env.client.get_workflow_handle(delivery_id(session_id))
    for _ in range(600):
        try:
            state = await handle.query('get_state', result_type=DeliveryState)
        except RPCError:
            pass
        else:
            if condition(state):
                return state
        await asyncio.sleep(0.05)
    raise AssertionError(what)


def ci_is(status: str):
    return lambda state: (state.waiting and state.progress.ci is not None
                          and state.progress.ci['status'] == status)


async def test_failed_ci_is_fixed_by_a_round_of_its_own_from_the_failed_logs(
        env, worker, repository_selection):
    worker.ci_results = [FAILED_CI, PASSED_CI]
    session_id = await ci_delivery(env, worker, repository_selection)
    state = await delivery_until(env, session_id, lambda state: (
        ci_is('passed')(state) and len(worker.comments) == 2), 'the CI never passed')
    # The round's authors were given the end of the failed job's log, and its result
    # was verified, reviewed and pushed again.
    instructions = [repair['review']['instructions'] for _, repair in worker.repairs]
    assert instructions and all(PUSHED in item and 'FAILED tests/test_rooms.py::test_lists'
                                in item for item in instructions)
    assert len(worker.published) == 2
    assert state.progress.ci == {
        'commit': PUSHED, 'status': 'passed', 'since': state.progress.ci['since'],
        'checks': [{'name': 'Backend tests', 'status': 'completed', 'conclusion': 'success',
                    'url': JOB_URL}],
        'error': None, 'fix_round': 1, 'pushed_outside': False}
    assert state.ci_fixes == 0 and state.ci_fix is None and state.instructions is None
    assert worker.comments == [
        f'CI failed on commit `{PUSHED[:12]}`: [Backend tests]({JOB_URL}). Started automatic '
        "fix round 1 of 6 from the failed checks' logs: the changes, then verification and "
        'code review. The CI of what it pushes is reported here again.',
        f'CI passes on commit `{PUSHED[:12]}`, pushed by automatic fix round 1.']


async def test_failed_ci_is_only_reported_once_rounds_leave_the_same_failure(
        env, worker, repository_selection):
    worker.ci_results = [FAILED_CI]
    session_id = await ci_delivery(env, worker, repository_selection)
    state = await delivery_until(env, session_id, lambda state: (
        ci_is('failed')(state) and len(worker.comments) == 4), 'the CI was never reported')
    # The same failure after each of three rounds: no fourth one is worth starting.
    assert len(worker.published) == 4 and state.ci_fixes == 3
    for number in (1, 2, 3):
        assert f'Started automatic fix round {number} of 6' in worker.comments[number - 1]
    assert worker.comments[3] == (
        f'CI failed on commit `{PUSHED[:12]}`: [Backend tests]({JOB_URL}). After 3 automatic '
        'fix rounds in a row no further one starts on its own: The same failures remained '
        'after 3 rounds of fixes in a row. Mention me with what to fix to request a fix '
        'round.')
    assert len(state.ci_history) == 4


async def test_a_ci_fix_that_does_not_pass_verification_pushes_nothing_and_says_so(
        env, worker, repository_selection):
    worker.ci_results = [FAILED_CI]
    # The delivery passes; the fix round's correction never does.
    worker.verification_results = ['passed', 'failed']
    session_id = await ci_delivery(env, worker, repository_selection)
    await delivery_until(env, session_id, lambda state: (
        state.waiting and len(worker.comments) == 2), 'the fix round never ended')
    state = await delivery_until(env, session_id, ci_is('failed'), 'the CI was forgotten')
    assert len(worker.published) == 1
    assert worker.comments[1].startswith(
        f'Automatic fix round 1 for the CI failure on commit `{PUSHED[:12]}` ended without '
        'a push: ')
    assert worker.comments[1].endswith(
        'The branch keeps its earlier push. Mention me with what to fix to request a fix '
        'round.')
    # The earlier push and its pull request stay; nothing else starts on its own.
    assert state.progress.publication_status == 'completed' and state.progress.pull_request
    assert state.ci_fix is None and state.instructions is None and len(worker.ci_reads) == 1


THEIRS = "3" * 40
MOVED = "4" * 40


async def test_commits_that_conflict_with_the_push_are_taken_in_by_a_round_of_its_own(
        env, worker, repository_selection):
    worker.push_conflicts = [THEIRS, None]
    session_id = await ci_delivery(env, worker, repository_selection)
    state = await delivery_until(env, session_id, lambda state: (
        state.waiting and len(worker.published) == 1), 'the merge was never pushed')
    # The round's authors were told what the conflicting commits changed, and its result
    # was verified, reviewed and pushed as the merge of those commits.
    instructions = [repair['review']['instructions'] for _, repair in worker.repairs]
    assert instructions and all(
        THEIRS in item and '- src/Rooms.java' in item and '+their rooms change' in item
        for item in instructions)
    assert worker.resolved == [None, THEIRS]
    progress = state.progress
    assert progress.publication_status == 'completed' and progress.publication_error is None
    assert progress.pull_request_status == 'completed'
    assert state.merge_fix is None and state.instructions is None
    # No pull request was open to comment on when the round started.
    assert worker.comments == [
        'Automatic fix round 1 took the conflicting commits in and pushed the merge to '
        f'`generated/abc` at commit `{PUSHED[:12]}`.']


async def test_commits_that_keep_conflicting_stop_the_rounds_and_say_what_to_do(
        env, worker, repository_selection):
    # The branch moves on again after each round.
    worker.push_conflicts = [THEIRS, MOVED, "5" * 40]
    session_id = await ci_delivery(env, worker, repository_selection)
    state = await delivery_until(env, session_id, lambda state: (
        state.waiting and len(worker.resolved) == 3), 'the rounds never ended')
    assert worker.resolved == [None, THEIRS, MOVED] and not worker.published
    assert state.progress.publication_status == 'error'
    assert state.progress.publication_error.endswith(
        'After 2 automatic fix rounds in a row no further one starts on its own. Delete '
        'that branch on GitHub, or revert the conflicting commits on it, then retry the '
        'push.')
    assert state.merge_fix is None and state.instructions is None


async def test_ci_the_app_may_not_read_is_reported_in_the_progress(
        env, worker, repository_selection):
    worker.ci_results = [ApplicationError(CHECKS_DENIED, type=CHECKS_UNAVAILABLE,
                                          non_retryable=True)]
    session_id = await ci_delivery(env, worker, repository_selection)
    state = await delivery_until(env, session_id, ci_is('unavailable'),
                                 'the unreadable CI was never reported')
    assert state.progress.ci['error'] == CHECKS_DENIED
    assert worker.comments == [] and len(worker.published) == 1


OUTSIDE = "6" * 40


async def test_ci_of_a_commit_pushed_outside_the_delivery_is_only_reported(
        env, worker, repository_selection):
    # Someone else pushed to the pull request before its CI was first read, and that
    # head commit's checks fail.
    worker.ci_results = [{**FAILED_CI, "commit": OUTSIDE, "pushed_outside": True}]
    session_id = await ci_delivery(env, worker, repository_selection)
    state = await delivery_until(env, session_id, ci_is('failed'),
                                 'the outside commit\'s CI was never reported')
    ci = state.progress.ci
    assert ci['commit'] == OUTSIDE and ci['pushed_outside'] is True and ci['fix_round'] == 0
    # No automatic fix round and no comment about it.
    assert worker.comments == [] and len(worker.published) == 1
    assert state.ci_fixes == 0 and state.ci_fix is None and not worker.repairs
