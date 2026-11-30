import asyncio
from datetime import timedelta
from typing import Any

from temporalio import workflow
from temporalio.common import RetryPolicy

from app.agent_workflows.workflows import AgentWorkflow

with workflow.unsafe.imports_passed_through():
    from app.review.activities import PART_KEY, plan_review_parts, review_changes
    from app.review.models import MAX_FINDINGS

# Marks the workflow code that plans a round's parts first and reviews them side by
# side; before, each part's run named the next, which then ran after it.
PARALLEL_PARTS_PATCH = 'parallel-review-parts'


@workflow.defn
class ReviewWorkflow(AgentWorkflow):
    STAGE = 'review'

    @workflow.run
    async def run(self, session_id: str, context: dict[str, Any]) -> dict[str, Any]:
        # A large change is reviewed in parts, one agent run each; their findings add up.
        if workflow.patched(PARALLEL_PARTS_PATCH):
            return await self._parts_side_by_side(session_id, context)
        result = await self._run_agent(review_changes, session_id, context)
        findings = list(result.get('findings') or [])
        while 'next_part' in result:
            result = await self._run_agent(review_changes, session_id,
                                           {**context, PART_KEY: result['next_part']})
            findings += result.get('findings') or []
        return {**result, 'findings': findings[:MAX_FINDINGS]}

    async def _parts_side_by_side(self, session_id: str,
                                  context: dict[str, Any]) -> dict[str, Any]:
        """Review every part of the round at once; their findings in the parts' order."""
        planned = await workflow.execute_activity(
            plan_review_parts, args=[session_id, context],
            start_to_close_timeout=timedelta(minutes=10),
            retry_policy=RetryPolicy(maximum_attempts=3))
        count = max(int(planned.get('parts') or 1), 1)
        runs = [asyncio.create_task(self._run_agent(
            review_changes, session_id, {**context, PART_KEY: part} if part else context))
            for part in range(count)]
        try:
            results = await asyncio.gather(*runs)
        except BaseException:
            # One part failed the round: the others' runs are cancelled.
            for run in runs:
                run.cancel()
            await asyncio.gather(*runs, return_exceptions=True)
            raise
        findings = [finding for result in results for finding in result.get('findings') or []]
        last = {key: value for key, value in results[-1].items() if key != 'next_part'}
        return {**last, 'findings': findings[:MAX_FINDINGS]}
