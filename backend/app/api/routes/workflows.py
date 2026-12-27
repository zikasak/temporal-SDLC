import base64
import binascii

from fastapi import APIRouter, Depends, HTTPException, Request

from app.api.errors import http_error
from app.api.routes.auth import require_permission, require_user
from fastapi.responses import JSONResponse

from app.tasks.deletion import DeletionFailed, delete_task_flow
from app.temporal.executions import (
    MAX_WORKFLOW_ID_LENGTH, WORKFLOW_TYPES, InvalidFilter, InvalidPageToken, check_filters,
    list_executions,
)

router = APIRouter(prefix="/workflows")


@router.get("")
async def list_workflows(request: Request, type: str | None = None,
                         page_token: str | None = None,
                         repository: str | None = None, branch: str | None = None,
                         origin: str | None = None, parent: str | None = None,
                         top_level: bool = False):
    # Malformed filters answer 422 before the caller is authenticated or Temporal is asked.
    if type and type not in WORKFLOW_TYPES:
        raise HTTPException(status_code=422, detail=f"Unknown workflow type: {type}")
    try:
        check_filters(repository, branch, origin, parent, top_level)
    except InvalidFilter as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if page_token:
        try:
            base64.b64decode(page_token, altchars=b"-_", validate=True)
        except (binascii.Error, ValueError) as exc:
            raise HTTPException(status_code=422, detail="Invalid page token.") from exc
    user = await require_user(request)
    try:
        return await list_executions(type or None, page_token or None, repository=repository,
                                     branch=branch, origin=origin,
                                     parent=parent, top_level=top_level, user=user)
    except (InvalidPageToken, InvalidFilter) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        raise http_error(exc) from exc


@router.delete("/{workflow_id}")
async def delete_workflow(workflow_id: str, user: dict = Depends(require_permission("flows.delete"))):
    """Delete a task flow for good; see app.tasks.deletion."""
    if len(workflow_id) > MAX_WORKFLOW_ID_LENGTH:
        raise HTTPException(status_code=404, detail="Task flow not found")
    try:
        return await delete_task_flow(workflow_id, user)
    except DeletionFailed as exc:
        return JSONResponse(status_code=exc.status,
                            content={"detail": exc.detail, "failed_step": exc.step})
    except Exception as exc:
        raise http_error(exc) from exc
