"""What a session's user can mention while answering (app.mentions), and the read-only
contents of what was mentioned."""
import logging

from fastapi import APIRouter, HTTPException, Query

from app.mentions import index
from app.mentions.index import FileView, MentionIndex, SkillView

logger = logging.getLogger(__name__)
router = APIRouter(prefix='/mentions')

NOT_CHECKED_OUT = 'The repository is not checked out yet'
# The longest path the viewer is asked for; git paths are bounded far below this.
MAX_PATH_CHARS = 4096


def _error(exc: Exception) -> HTTPException:
    if isinstance(exc, index.UnknownSession):
        return HTTPException(status_code=404, detail='Session not found')
    if isinstance(exc, index.NotCheckedOut):
        return HTTPException(status_code=409, detail=NOT_CHECKED_OUT)
    if isinstance(exc, index.NotFound):
        return HTTPException(status_code=404, detail='Not found in this session')
    logger.exception('Mention request failed')
    return HTTPException(status_code=503, detail='The repository cannot be read')


@router.get('/{session_id}')
async def get_mention_index(session_id: str) -> MentionIndex:
    try:
        return await index.mention_index(session_id)
    except Exception as exc:
        raise _error(exc) from exc


@router.get('/{session_id}/file')
async def get_mentioned_file(
        session_id: str, path: str = Query(min_length=1, max_length=MAX_PATH_CHARS),
) -> FileView:
    try:
        return await index.read_file(session_id, path)
    except Exception as exc:
        raise _error(exc) from exc


@router.get('/{session_id}/skills/{name}')
async def get_mentioned_skill(session_id: str, name: str) -> SkillView:
    try:
        return await index.read_skill(session_id, name)
    except Exception as exc:
        raise _error(exc) from exc
