from typing import Any

from temporalio import workflow

from app.agent_workflows.workflows import AgentWorkflow

with workflow.unsafe.imports_passed_through():
    from app.surface_tests.activities import write_surface_tests


@workflow.defn
class SurfaceTestsWorkflow(AgentWorkflow):
    """The author of one declared surface's tests, on the test side."""
    STAGE = 'surface_tests'

    @workflow.run
    async def run(self, session_id: str, context: dict[str, Any]) -> dict[str, Any]:
        return await self._run_agent(write_surface_tests, session_id, context)
