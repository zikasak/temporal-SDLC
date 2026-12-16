import asyncio
from datetime import timedelta
from typing import Any

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError

with workflow.unsafe.imports_passed_through():
    from app.architecture.activities import architecture_turn, write_architecture_document
    from app.architecture.models import (
        FINISHED_STATUSES, SKIP_PROPOSAL_KEY, ArchitectureResult, ArchitectureState,
        architecture_problems, can_skip,
    )
    from app.architecture.source import handed_design, surface_delivery
    from app.temporal.activities import checkout_repository, read_http_surface, register_session
    from app.temporal.closing import end_cancelled
    from app.temporal.execution_fields import execution_fields
    from app.temporal.flags import FlowFlags, OpenStage, PendingStage, mark_skipped
    from app.temporal.interview import Interview, assistant_message, pending_questions
    from app.temporal.workflows import FLOW_ABANDONED, FLOW_ABANDONED_PATCH, _check_out

DISCUSSION_TOO_LONG = "This discussion is too long to continue. Finalize the architecture."
DRAFT_FAILED = "The LLM could not draft the architecture. Retry."
TURN_FAILED = "The LLM could not answer. Retry this message."
HAND_OVER_FAILED = "The repository could not be checked out for the delivery. Try again."
# Marks the workflow code that hands a project without an http surface straight to its
# delivery; sessions recorded before it always started an API design.
NO_HTTP_PATCH = "no-http-delivery"
NO_SKIP = ("A new service always goes through the architecture stage; only the stage of an "
           "API change can be skipped.")


@workflow.defn
class ArchitectureWorkflow(Interview[ArchitectureState], FlowFlags, PendingStage,
                           OpenStage):
    """One architecture session of a task: the LLM drafts the top-level architecture from
    the requirements (an API change starting from the repository's existing one, or
    proposing to skip the stage instead), and the user reviews it in a conversation of
    updates. Finalizing writes architecture.md and architecture.json; finalizing or
    confirming the skip of an API change ends the session and hands the task's API design
    to the requirements session, whose child it becomes. The session has no idle timeout."""

    INTERVIEWER = "architect"
    TOO_LONG = DISCUSSION_TOO_LONG

    @workflow.init
    def __init__(self, state: ArchitectureState) -> None:
        self.state = state
        if self.state.status not in FINISHED_STATUSES:
            if self._needs_draft():
                self.state.status = "drafting"
            elif self.state.messages and self.state.messages[-1]["role"] == "user":
                self.state.status = "turn_running"
            else:
                self.state.status = "interviewing"
        self._resume_status = self.state.status
        if (self.state.repository and not self.state.checkout
                and self.state.status not in FINISHED_STATUSES):
            self.state.status = "preparing"
        self._updates = 0
        self._turn_lock = asyncio.Lock()
        self._init_flags()
        self._init_pending()
        self._init_open_stage()

    def _flags(self) -> tuple[bool | None, bool | None]:
        """Waiting for the user while it asks questions or proposes skipping the stage."""
        return (self.state.status == "interviewing"
                and (self.state.skip_proposal is not None
                     or bool(pending_questions(self.state.messages))), None)

    def _needs_draft(self) -> bool:
        """Whether the session waits for its first draft (or the proposal made instead)."""
        return (self.state.structure is None and self.state.skip_proposal is None
                and not any(item["role"] == "assistant" for item in self.state.messages))

    @workflow.run
    async def run(self, state: ArchitectureState) -> ArchitectureResult | None:
        if self.state.pending:
            # Created by its task flow before the requirements were finalized.
            await self._wait_pending()
            return await self._stay_open(None)
        if self.state.task_flow_id:
            self._keep_flags()
        ready = await _check_out(self.state, self._resume_status)
        if ready and self.state.status in ("drafting", "turn_running"):
            async with self._turn_lock:
                await self._turn()
        while self.state.status not in FINISHED_STATUSES:
            seen = self._updates
            await workflow.wait_condition(
                lambda: self._updates != seen
                or self.state.status in FINISHED_STATUSES
                or workflow.info().is_continue_as_new_suggested())
            if (self.state.status not in FINISHED_STATUSES
                    and workflow.info().is_continue_as_new_suggested()):
                await workflow.wait_condition(workflow.all_handlers_finished)
                workflow.logger.info("Continuing as new")
                workflow.continue_as_new(self.state)
        await workflow.wait_condition(workflow.all_handlers_finished)
        await self._close_flags()
        if self.state.task_flow_id and self.state.status == "skipped":
            # The confirmed skip: the stage never ran, and is listed as skipped.
            mark_skipped()
        if self.state.status == "failed" or not (
                self.state.api_design_session_id or self.state.no_http):
            if workflow.patched(FLOW_ABANDONED_PATCH):
                # The session ended without handing the task on, so nothing of it will be
                # delivered: it was abandoned, and shows as cancelled.
                await end_cancelled(FLOW_ABANDONED)
            return None
        design = handed_design(self.state, workflow.info().workflow_id)
        if self.state.task_flow_id:
            design.task_flow_id = self.state.task_flow_id
        if self.state.no_http:
            # A project without an http surface has no API to design: the task flow closes
            # the API design as skipped and starts the delivery directly (FR-345, FR-348).
            delivery_session = self.state.next_session_id
            assert delivery_session is not None  # set only for a stage of a task flow
            delivery = surface_delivery(self.state, design, delivery_session)
            delivery.spec.checkout = self.state.delivery_checkout
            return await self._stay_open(ArchitectureResult(
                api_design_session_id=None, design=design, delivery=delivery))
        if workflow.info().parent is None:
            # Without a requirements session to follow it, the session starts the design
            # itself, which outlives it.
            await self._start_design_alone(design)
            return None
        # In a task flow, the session stays open as long as the task flow does.
        return await self._stay_open(ArchitectureResult(
            api_design_session_id=self.state.api_design_session_id, design=design))

    async def _start_design_alone(self, design: Any) -> None:
        session_id = self.state.api_design_session_id
        assert session_id is not None  # only a session that hands on starts its design
        await workflow.start_child_workflow(
            "ApiDesignWorkflow", design, id=session_id,
            parent_close_policy=workflow.ParentClosePolicy.ABANDON,
            **execution_fields(design.repository))
        workflow.logger.info("API design %s started", session_id)
        try:
            await workflow.execute_activity(
                register_session, session_id,
                start_to_close_timeout=timedelta(minutes=1),
                retry_policy=RetryPolicy(maximum_attempts=3))
        except ActivityError as exc:
            workflow.logger.warning("API design %s not recorded: %s", session_id,
                                    exc.cause or exc)

    @workflow.query
    def get_state(self) -> ArchitectureState:
        return self.state

    async def _hand_over(self) -> bool:
        """Name what the session hands the task on to: in a task flow, the API design the
        task flow reserved for the task, or, for a project without an http surface, its
        delivery directly. False when the delivery's repository could not be checked
        out; the session then stays open."""
        if (self.state.task_flow_id and self.state.next_session_id
                and workflow.patched(NO_HTTP_PATCH) and await self._without_http()):
            try:
                # The delivery is named after the ID reserved for the API design, which
                # never runs: it works in a checkout of its own under that ID.
                self.state.delivery_checkout = await workflow.execute_activity(
                    checkout_repository,
                    args=[self.state.next_session_id, self.state.repository],
                    start_to_close_timeout=timedelta(minutes=10),
                    retry_policy=RetryPolicy(maximum_attempts=3),
                )
            except ActivityError as exc:
                workflow.logger.warning("Delivery checkout failed: %s", exc.cause or exc)
                return False
            self.state.no_http = True
            self.state.api_design_session_id = None
            return True
        self.state.api_design_session_id = (self.state.next_session_id
                                            or f"api-design-session-{workflow.uuid4().hex}")
        return True

    async def _without_http(self) -> bool:
        """Whether the project's descriptor declares surfaces and no http one."""
        if not self.state.repository or not self.state.checkout:
            return False
        try:
            declared = bool(await workflow.execute_activity(
                read_http_surface, workflow.info().workflow_id,
                start_to_close_timeout=timedelta(minutes=1),
                retry_policy=RetryPolicy(maximum_attempts=3),
            ))
            self.state.http_surface = declared
            return not declared
        except ActivityError as exc:
            # Without the descriptor the project is judged as it always was.
            workflow.logger.warning("Surfaces not read: %s", exc.cause or exc)
            return False

    async def _turn(self) -> bool:
        drafting = self.state.structure is None
        self.state.status = "drafting" if drafting else "turn_running"
        self.state.error = None
        try:
            result = await workflow.execute_activity(
                architecture_turn,
                self.state,
                start_to_close_timeout=timedelta(minutes=8),
                schedule_to_close_timeout=timedelta(minutes=9),
                retry_policy=RetryPolicy(maximum_attempts=1),
            )
        except ActivityError as exc:
            workflow.logger.warning("Architecture turn failed: %s", exc.cause or exc)
            self.state.error = DRAFT_FAILED if drafting else TURN_FAILED
            self.state.status = "interviewing"
            return False
        message = assistant_message(result)
        if result.get("skip_reason") and can_skip(self.state) and not self.state.skip_declined:
            message[SKIP_PROPOSAL_KEY] = result["skip_reason"]  # type: ignore[literal-required]
            self.state.messages.append(message)
            self.state.skip_proposal = {"reason": result["skip_reason"],
                                        "message_index": len(self.state.messages) - 1}
        else:
            self.state.messages.append(message)
            self.state.structure = result["structure"]
            if result.get("requirements") is not None:
                # With the components the architect assigned them, which the API design
                # and the delivery's contracts/requirements.json receive.
                self.state.requirements = result["requirements"]
        self.state.status = "interviewing"
        return True

    def _check_open(self) -> None:
        if self.state.status != "interviewing":
            raise ValueError("The architecture session is not waiting for a message.")
        if self.state.messages and self.state.messages[-1]["role"] == "user":
            raise ValueError("Retry the unanswered message before sending another.")

    def _questions_open(self) -> bool:
        # A message while a skip proposal is open declines the proposal instead.
        return super()._questions_open() and self.state.skip_proposal is None

    def _user_replies(self) -> None:
        """A message or answers while a skip proposal is open decline the proposal and
        say what the architecture should cover."""
        if self.state.skip_proposal is not None:
            workflow.logger.info("The user declined skipping the stage")
            self.state.skip_proposal = None
            self.state.skip_declined = True

    def _retryable(self) -> bool:
        return self.state.status == "interviewing" and (
            self._needs_draft()
            or bool(self.state.messages) and self.state.messages[-1]["role"] == "user")

    @workflow.update
    async def retry_message(self) -> None:
        """Run the failed drafting or interviewer turn again."""
        self._updates += 1
        async with self._turn_lock:
            if not self._retryable():
                raise ApplicationError("There is no failed turn to retry.")
            await self._turn()

    @retry_message.validator
    def validate_retry_message(self) -> None:
        if not self._retryable():
            raise ValueError("There is no failed drafting or turn to retry.")

    @workflow.update
    async def finalize(self) -> None:
        self._updates += 1
        async with self._turn_lock:
            if (self.state.status != "interviewing"
                    or architecture_problems(self.state.structure)):
                raise ApplicationError("The architecture cannot be finalized now.")
            self.state.status = "finalizing"
            self.state.error = None
            try:
                self.state.document = await workflow.execute_activity(
                    write_architecture_document,
                    args=[workflow.info().workflow_id, self.state.structure],
                    start_to_close_timeout=timedelta(minutes=1),
                    schedule_to_close_timeout=timedelta(minutes=3),
                    retry_policy=RetryPolicy(maximum_attempts=3),
                )
            except ActivityError as exc:
                workflow.logger.warning("Architecture document failed: %s", exc.cause or exc)
                self.state.status = "interviewing"
                self.state.error = "The architecture document could not be written. Try again."
                return
            workflow.logger.info("Architecture finalized")
            if not await self._hand_over():
                self.state.status = "interviewing"
                self.state.error = HAND_OVER_FAILED
                return
            self.state.skip_proposal = None
            self.state.status = "completed"

    @finalize.validator
    def validate_finalize(self) -> None:
        if self.state.status != "interviewing":
            raise ValueError("Wait for the running turn to finish before finalizing, or the "
                             "session is already finalized or skipped.")
        if self.state.messages and self.state.messages[-1]["role"] == "user":
            raise ValueError("Retry the unanswered message before finalizing.")
        problems = architecture_problems(self.state.structure)
        if problems:
            raise ValueError("Fix these problems first: " + " ".join(problems))

    @workflow.update
    async def skip(self) -> None:
        """Skip the stage of an API change: the repository's architecture stays as it is
        and the API design starts with it."""
        self._updates += 1
        async with self._turn_lock:
            if self.state.status != "interviewing" or not can_skip(self.state):
                raise ApplicationError("The architecture stage cannot be skipped now.")
            workflow.logger.info("Architecture stage skipped")
            self.state.error = None
            if not await self._hand_over():
                self.state.error = HAND_OVER_FAILED
                return
            self.state.skip_proposal = None
            # A draft made so far is discarded.
            self.state.structure = None
            self.state.status = "skipped"

    @skip.validator
    def validate_skip(self) -> None:
        if not can_skip(self.state):
            raise ValueError(NO_SKIP)
        if self.state.status in FINISHED_STATUSES or self.state.status == "finalizing":
            raise ValueError("The architecture session is already finalized, skipped or "
                             "failed.")
        if self.state.status != "interviewing":
            raise ValueError("Wait for the drafting or the running turn to finish before "
                             "skipping.")
