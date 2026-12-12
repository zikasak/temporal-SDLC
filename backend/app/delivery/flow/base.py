"""What every mixin of DeliveryWorkflow can rely on the workflow to hold."""
from typing import TYPE_CHECKING, Any

from temporalio import workflow

with workflow.unsafe.imports_passed_through():
    from app.delivery.models import DeliveryProgress, DeliveryState, TaskSpec


class FlowBase:
    """Declares, for the type checker alone, the attributes DeliveryWorkflow sets in its
    `__init__` and the methods its mixins call on one another."""

    state: DeliveryState
    spec: TaskSpec
    progress: DeliveryProgress
    _child_ids: dict[str, int]
    _correcting: list[dict[str, Any]]
    _review_next: tuple[str | None, list[Any]] | None
    _review_ahead: dict[str, Any] | None

    def _onboarding_code_changed(self) -> bool:
        """Whether this is an onboarding that changed the repository's existing code, for a
        bug the user confirmed, under the workflow code that then lets the code's author
        correct those changes for review findings and has the repository's unit tests'
        author update the tests they break."""
        # Imported here: the stages module imports this one.
        from app.delivery.flow.stages import ONBOARDING_CODE_CHANGED_PATCH
        return bool(self.spec.onboarding and self.progress.existing_code_changed
                    and workflow.patched(ONBOARDING_CODE_CHANGED_PATCH))

    def _stub_findings(self) -> bool:
        """Whether review findings about the stubs of a component contract go to the
        component tests' author, which corrects the docstrings the delivery added, under
        the workflow code that does so. Before, they were left to the user."""
        # Imported here: the stages module imports this one.
        from app.delivery.flow.stages import STUB_DOCSTRINGS_PATCH
        return workflow.patched(STUB_DOCSTRINGS_PATCH)

    if TYPE_CHECKING:
        # The mixins are one workflow: a method of one that another calls is not known
        # to the checker from the mixin's own class.
        def __getattr__(self, name: str) -> Any: ...
