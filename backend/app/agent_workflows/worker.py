"""Host-only Temporal worker for every sandboxed stage, in one process.

Each stage keeps its own task queue and a Worker that runs one activity at a time, so
stages neither wait on one another nor run two containers of the same stage at once.
Code review is the exception: the parts of one round run side by side, up to
REVIEW_CONCURRENCY at once.
Run with `python -m app.agent_workflows.worker`.
"""
import asyncio
import logging

from temporalio.client import Client
from temporalio.worker import Worker

from app import docker_agents

from app.config import (
    COMPONENT_TEST_GENERATION_TASK_QUEUE, DIAGNOSIS_TASK_QUEUE, DOCUMENTATION_TASK_QUEUE, IMPLEMENTATION_TASK_QUEUE,
    REVIEW_CONCURRENCY, REVIEW_TASK_QUEUE, ROUTING_TASK_QUEUE, SURFACE_TEST_GENERATION_TASK_QUEUE,
    TEMPORAL_ADDRESS, TEST_GENERATION_TASK_QUEUE, UNIT_TEST_GENERATION_TASK_QUEUE,
    VERIFICATION_TASK_QUEUE,
)
from app.agent_workflows.interruption import InterruptionInterceptor
from app.diagnosis.activities import diagnose_failure
from app.diagnosis.workflows import DiagnosisWorkflow
from app.documentation.activities import write_documentation
from app.documentation.workflows import DocumentationWorkflow
from app.implementation.activities import implement_service
from app.implementation.workflows import ImplementationWorkflow
from app.logging_setup import configure_logging
from app.review.activities import plan_review_parts, review_changes
from app.review.workflows import ReviewWorkflow
from app.routing.activities import route_requirements
from app.routing.workflows import ObservabilityWorkflow
from app.settings.storage import ensure_schema as ensure_settings_schema
from app.temporal.lifecycle import run_worker
from app.surface_tests.activities import write_surface_tests
from app.surface_tests.workflows import SurfaceTestsWorkflow
from app.surfaces.activities import (
    runner_changes, smoke_test_surfaces, stage_surface_files, verify_surfaces,
)
from app.test_generation.activities import generate_service_tests
from app.test_generation.components import generate_component_tests
from app.test_generation.workflows import ComponentTestGenerationWorkflow, TestGenerationWorkflow
from app.unit_tests.activities import write_unit_tests
from app.unit_tests.workflows import UnitTestsWorkflow
from app.verification.activities import (
    build_baseline, build_component_runner, build_repository_tests, run_component_suite,
    snapshot_repository_tests, verify_documentation, verify_service,
)
from app.verification.checks import analyze_checks_failure, run_repository_checks
from app.verification.workflows import VerificationWorkflow

logger = logging.getLogger(__name__)

# (label, task queue, workflow, activities) of each sandboxed stage.
STAGES = (
    ('Routing', ROUTING_TASK_QUEUE, ObservabilityWorkflow, [route_requirements]),
    ('Implementation', IMPLEMENTATION_TASK_QUEUE, ImplementationWorkflow, [implement_service]),
    ('Test generation', TEST_GENERATION_TASK_QUEUE, TestGenerationWorkflow,
     [generate_service_tests]),
    # A queue of its own, so that a change's two authors write their suites side by side.
    ('Component test generation', COMPONENT_TEST_GENERATION_TASK_QUEUE,
     ComponentTestGenerationWorkflow, [generate_component_tests]),
    # The repository's own unit tests, on the test side beside the contract tests.
    ('Unit test generation', UNIT_TEST_GENERATION_TASK_QUEUE, UnitTestsWorkflow,
     [write_unit_tests]),
    # A declared surface's tests, written inside its tests_dir alone (NFR-24).
    ('Surface test generation', SURFACE_TEST_GENERATION_TASK_QUEUE, SurfaceTestsWorkflow,
     [write_surface_tests]),
    ('Verification', VERIFICATION_TASK_QUEUE, VerificationWorkflow,
     [verify_service, build_baseline, snapshot_repository_tests, build_repository_tests,
      verify_documentation, build_component_runner, run_component_suite,
      run_repository_checks, analyze_checks_failure, runner_changes, verify_surfaces, smoke_test_surfaces,
      stage_surface_files]),
    ('Diagnosis', DIAGNOSIS_TASK_QUEUE, DiagnosisWorkflow, [diagnose_failure]),
    ('Code review', REVIEW_TASK_QUEUE, ReviewWorkflow, [plan_review_parts, review_changes]),
    ('Documentation', DOCUMENTATION_TASK_QUEUE, DocumentationWorkflow, [write_documentation]),
)


async def main() -> None:
    configure_logging()
    # The pinned images some stages build on, such as the browser tests' Playwright image,
    # pulled in the background: no stage that does not need them waits, and one that does
    # waits for this same pull (docker_agents.ensure_image).
    prepull = asyncio.create_task(docker_agents.ensure_images(docker_agents.PREPULLED_IMAGES),
                                  name='prepull images')
    await ensure_settings_schema()
    client = await Client.connect(TEMPORAL_ADDRESS)
    workers = []
    for label, task_queue, workflow_type, activities in STAGES:
        workers.append(Worker(client, task_queue=task_queue, workflows=[workflow_type],
                              activities=activities,
                              max_concurrent_activities=(REVIEW_CONCURRENCY
                                                         if task_queue == REVIEW_TASK_QUEUE
                                                         else 1),
                              interceptors=[InterruptionInterceptor()]))
        logger.info('%s worker started on %s', label, task_queue)
    try:
        await run_worker(*workers)
    finally:
        prepull.cancel()
        await asyncio.gather(prepull, return_exceptions=True)


if __name__ == '__main__':
    asyncio.run(main())
