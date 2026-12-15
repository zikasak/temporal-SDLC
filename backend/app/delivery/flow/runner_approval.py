"""A delivery that changes a surface's runner code waits for the administrator's decision
on the digest of its branch's runner files before verification runs them (FR-340, NFR-26)."""
from datetime import timedelta
from typing import Any

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError

from app.delivery.flow.base import FlowBase

with workflow.unsafe.imports_passed_through():
    from app.config import VERIFICATION_TASK_QUEUE
    from app.delivery.causes import with_cause
    from app.delivery.models import TASK_IDLE_TIMEOUT
    from app.temporal.closing import end_cancelled

# Marks the workflow code that checks whether the delivery changed runner code and waits
# for its approval; a run that began before it verifies as it did.
RUNNER_APPROVAL_PATCH = 'surface-runner-approval'
REJECTED = 'The administrator rejected the runner code of the surface{plural} {names}.'


class RunnerApproval(FlowBase):
    """The wait for the approval of changed runner code."""

    @workflow.signal
    def runner_decided(self, decision: Any) -> None:
        """Signal: the administrator decided on the branch digest of a surface's runner
        files, `{'surface', 'digest', 'decision': 'approve' | 'reject'}`. A decision on
        a digest this delivery is not waiting for changes nothing."""
        if not isinstance(decision, dict):
            return
        status = {'approve': 'approved', 'reject': 'rejected'}.get(decision.get('decision'))
        if status is None:
            return
        for entry in self.progress.runner_approvals:
            if (entry.get('surface') == decision.get('surface')
                    and entry.get('digest') == decision.get('digest')):
                entry['status'] = status

    def _runner_pending(self) -> bool:
        """Whether the delivery waits for the administrator's decision."""
        return any(entry.get('status') == 'pending'
                   for entry in self.progress.runner_approvals)

    def _runner_rejected(self) -> list[str]:
        return [str(entry.get('surface')) for entry in self.progress.runner_approvals
                if entry.get('status') == 'rejected']

    async def _await_runner_approval(self) -> bool:
        """Find out whether the delivery changed the runner code of a surface and, when it
        did, wait for the administrator's approval of every changed surface. True when
        verification may go on. A rejection ends the delivery as cancelled, and its task
        flow with it; false only when nobody decided in time."""
        repository = self.spec.repository
        if not self.spec.checkout or not repository or not repository.get('full_name'):
            return True
        try:
            entries = await workflow.execute_activity(
                'runner_changes',
                args=[self.spec.session_id, workflow.info().workflow_id,
                      repository['full_name'], repository['branch']],
                task_queue=VERIFICATION_TASK_QUEUE, result_type=list,
                start_to_close_timeout=timedelta(minutes=5),
                retry_policy=RetryPolicy(maximum_attempts=2))
        except ActivityError as exc:
            # Without an answer nothing is known to have changed: verify as before.
            workflow.logger.warning('Runner changes not read: %s', exc.cause or exc)
            return True
        self.progress.runner_approvals = [
            item for item in entries if isinstance(item, dict)]
        if self._runner_pending():
            self.progress.verification_status = 'waiting'
            workflow.logger.info('Waiting for the approval of changed runner code')
            try:
                await workflow.wait_condition(
                    lambda: not self._runner_pending(), timeout=TASK_IDLE_TIMEOUT)
            except TimeoutError:
                self.progress.verification_status = 'error'
                self.progress.verification_error = (
                    'Nobody decided on the changed runner code in time; retry to wait again.')
                return False
        rejected = self._runner_rejected()
        if rejected:
            self.progress.verification_status = 'error'
            self.progress.verification_error = REJECTED.format(
                plural='s' if len(rejected) > 1 else '', names=', '.join(rejected))
            await end_cancelled(self.progress.verification_error)
        return True

    async def _run_surfaces(self, names: list[str]) -> dict[str, Any] | None:
        """Run the runner of each surface the criteria were routed to, and read the JUnit
        reports they wrote: a verification result, or None when the run could not be made
        (its error is then recorded). The runner files are the base branch's, or the
        delivery branch's once the administrator approved their digest."""
        repository = self.spec.repository
        try:
            return await workflow.execute_activity(
                'verify_surfaces',
                args=[self.spec.session_id, (repository or {}).get('full_name', ''), names,
                      None],
                task_queue=VERIFICATION_TASK_QUEUE, result_type=dict,
                start_to_close_timeout=timedelta(minutes=45),
                heartbeat_timeout=timedelta(minutes=2),
                retry_policy=RetryPolicy(maximum_attempts=1))
        except ActivityError as exc:
            workflow.logger.warning('The surfaces could not be run: %s', exc.cause or exc)
            self.progress.verification_error = with_cause(
                'The surfaces the criteria were routed to could not be run.', exc)
            self.progress.verification_status = 'error'
            return None
