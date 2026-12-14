from datetime import timedelta
from typing import Any

from temporalio import workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from app.chat_requirements.activities import prepare_requirements
    from app.temporal.deadline import CHAT_ANSWER_HEARTBEAT

# Reading long documents and summarising them in chunks may take many model requests.
PREPARATION_TIMEOUT = timedelta(minutes=45)


@workflow.defn
class RequirementsPreparationWorkflow:
    """A preparation of a requirements interview from a chat branch: its result is the
    prepared task description, kind and requirements the user reviews in a preview. Not a
    message of the chat; nothing is stored for the preview."""

    @workflow.run
    async def run(self, messages: Any, session_id: str | None = None) -> dict[str, Any]:
        return await workflow.execute_activity(
            prepare_requirements,
            args=[messages, session_id],
            start_to_close_timeout=PREPARATION_TIMEOUT,
            schedule_to_close_timeout=PREPARATION_TIMEOUT + timedelta(minutes=1),
            heartbeat_timeout=CHAT_ANSWER_HEARTBEAT,
            retry_policy=RetryPolicy(maximum_attempts=1),
        )
