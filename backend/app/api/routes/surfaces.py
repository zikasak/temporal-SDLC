"""Surfaces and the approval of their runner code: listed to every signed-in user, decided
by the administrator only."""
import logging
import re
from typing import Literal

import psycopg
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict

from app.api.routes.auth import require_permission
from app.surfaces import approvals, service

logger = logging.getLogger(__name__)
router = APIRouter(prefix='/surfaces')

STORAGE_UNAVAILABLE = 'Surface storage is unavailable'
REPOSITORY = re.compile(r'[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}')
DIGEST = re.compile(r'[0-9a-f]{64}')
SEGMENT = re.compile(r'[A-Za-z0-9_.-]{1,100}')
SURFACE_NAME = re.compile(r'[a-z0-9][a-z0-9_-]{0,39}')


class DecisionBody(BaseModel):
    model_config = ConfigDict(extra='forbid')

    decision: Literal['approve', 'reject']


def _unavailable(exc: Exception) -> HTTPException:
    logger.error('Surface storage failed', exc_info=exc)
    return HTTPException(status_code=503, detail=STORAGE_UNAVAILABLE)


@router.get('')
async def list_surfaces(repository: str | None = None, status: str | None = None):
    if repository is not None and not REPOSITORY.fullmatch(repository):
        raise HTTPException(status_code=422, detail='repository: must be owner/name.')
    if status is not None and status not in approvals.STATUSES:
        raise HTTPException(status_code=422,
                            detail='status: must be pending, approved or rejected.')
    try:
        return await service.list_approvals(repository, status)
    except (OSError, psycopg.Error) as exc:
        raise _unavailable(exc) from exc


@router.put('/{owner}/{repo}/{surface}/digests/{digest}/decision')
async def decide(owner: str, repo: str, surface: str, digest: str, body: DecisionBody,
                 user: dict = Depends(require_permission("surfaces.decide"))):
    # require_permission answers 403 without the permission, by the database.
    full_name = f'{owner}/{repo}'
    if (not SEGMENT.fullmatch(owner) or not SEGMENT.fullmatch(repo)
            or not SURFACE_NAME.fullmatch(surface) or not DIGEST.fullmatch(digest.lower())):
        raise HTTPException(status_code=404, detail='Surface digest not found')
    try:
        return await service.decide(full_name, surface, digest.lower(), body.decision,
                                    str(user.get('login') or user['id']))
    except approvals.NotFound as exc:
        raise HTTPException(status_code=404, detail='Surface digest not found') from exc
    except approvals.NotCurrent as exc:
        raise HTTPException(
            status_code=409,
            detail='The surface\'s runner files changed since this digest; decide on its '
                   'current digest.') from exc
    except (OSError, psycopg.Error) as exc:
        raise _unavailable(exc) from exc
