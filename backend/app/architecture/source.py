"""The architecture session a finished requirements session hands its task to. Safe to
import from workflow code."""

import dataclasses
from typing import Any, cast

from app.api_design.models import ApiDesignState, empty_api
from app.delivery.models import DeliveryState, TaskSpec
from app.api_design.source import design_state
from app.architecture.models import (
    ArchitectureState,
    normalize_structure,
    render_architecture_markdown,
)
from app.requirements.models import RequirementsState


def architecture_state(session_id: str, source: RequirementsState,
                       requirements_document: str) -> ArchitectureState:
    """The start of the architecture session of requirements session `session_id`."""
    design = design_state(session_id, source, requirements_document)
    contract = source.contract or {}
    return ArchitectureState(
        source_session_id=session_id,
        kind="api_change" if source.kind == "api_change" else "new_service",
        requirements=design.requirements,
        requirements_document=design.requirements_document,
        change_document=design.change_document,
        existing_architecture=contract.get("architecture"),
        existing_structure=contract.get("architecture_structure"),
        repository=source.repository,
        design=design,
    )


def surface_delivery(state: ArchitectureState, design: ApiDesignState,
                     session_id: str) -> DeliveryState:
    """The delivery of a task whose project has no http surface, which the architecture
    stage hands on directly: there is no API to design, so the task is built as a change
    to the repository, its criteria routed to the declared surfaces. The repository's own
    contract is what the delivery starts from, and what the task required joins it when the
    delivery publishes; `http_surface` False keeps contracts/api.json and openapi.yaml out
    of it (FR-345, FR-348)."""
    contract = design.contract or {}
    own = list(contract.get("requirements") or [])
    own_by_id = {item["id"]: item for item in own}
    kept_ids = {item["id"] for item in design.requirements}

    def _comparable(item: Any) -> dict[str, Any]:
        return {**item, "component": item.get("component") or None}

    # What the task created, and what it changed under an ID the contract already has: a
    # changed requirement replaces the contract's version when the delivery publishes.
    added = [item for item in design.requirements
             if item["id"] not in own_by_id
             or _comparable(item) != _comparable(own_by_id[item["id"]])]
    retired = [item for item in own if item["id"] not in kept_ids]
    return DeliveryState(spec=TaskSpec(
        session_id=session_id,
        requirements=own,
        requirements_document=contract.get("requirements_document") or "",
        api=empty_api(),
        kind=design.kind,
        brief={"requirements": added,
               "requirements_document": design.change_document or design.requirements_document,
               "retired": retired},
        language=design.language,
        repository=design.repository,
        checkout=state.checkout,
        architecture=design.architecture,
        architecture_structure=design.architecture_structure,
        http_surface=False,
    ))


def handed_design(state: ArchitectureState, session_id: str) -> ApiDesignState:
    """The API design a finalized or skipped architecture session `session_id` starts."""
    design = dataclasses.replace(state.design or ApiDesignState(
        source_session_id=state.source_session_id, requirements=state.requirements,
        requirements_document=state.requirements_document, kind=state.kind,
        repository=state.repository))
    design.architecture_session_id = session_id
    if state.requirements:
        # The task's requirements as the architect left them: with the components it
        # assigned, which the delivery writes to contracts/requirements.json.
        design.requirements = list(state.requirements)
    if state.status == "skipped":
        # The repository's architecture stays as it is.
        design.architecture = state.existing_architecture
        design.architecture_structure = cast(dict[str, Any] | None, state.existing_structure)
    else:
        structure = normalize_structure(state.structure)
        design.architecture = render_architecture_markdown(structure)
        design.architecture_structure = dict(structure)
    return design
