from typing import Any

from temporalio import workflow

from app.agent_workflows.workflows import AgentWorkflow

with workflow.unsafe.imports_passed_through():
    from app.unit_tests.activities import write_unit_tests


@workflow.defn
class UnitTestsWorkflow(AgentWorkflow):
    """The author of the repository's own unit tests, on the test side."""
    STAGE = 'unit_tests'

    @workflow.run
    async def run(self, session_id: str, context: dict[str, Any]) -> dict[str, Any]:
        return await self._run_agent(write_unit_tests, session_id, context)
