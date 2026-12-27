"""Global skills: listed to every signed-in user, managed with skills.manage."""
import json
import logging
from typing import Any

import psycopg
from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, ValidationError
from starlette.datastructures import UploadFile

from app.api.errors import validation_detail
from app.api.routes.auth import require_user
from app.auth import storage as auth_storage
from app.skills import storage
from app.skills.files import SkillError
from app.skills.uploads import MAX_UPLOAD_BYTES, ParsedSkill, SkillTooLarge, parse_upload

logger = logging.getLogger(__name__)
router = APIRouter(prefix='/skills')

STORAGE_UNAVAILABLE = 'Skill storage is unavailable'
# Room for the form's boundaries and the stage fields around the file.
FORM_OVERHEAD_BYTES = 64 * 1024
TOO_LARGE = f'A skill upload may be at most {MAX_UPLOAD_BYTES // (1024 * 1024)} MB.'
UPLOAD_SCHEMA = {
    'requestBody': {
        'required': True,
        'content': {'multipart/form-data': {'schema': {
            'type': 'object', 'required': ['file'],
            'properties': {
                'file': {'type': 'string', 'format': 'binary',
                         'description': 'A .zip of the skill folder or a single SKILL.md'},
                'workflow_types': {'type': 'array', 'items': {'type': 'string'}},
            },
        }}},
    },
}


class StagesInput(BaseModel):
    model_config = ConfigDict(extra='forbid')

    workflow_types: list[str]


def _error(exc: Exception) -> HTTPException:
    if isinstance(exc, HTTPException):
        return exc
    if isinstance(exc, storage.SkillNotFound):
        return HTTPException(status_code=404, detail='Skill not found')
    if isinstance(exc, storage.SkillConflict):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, SkillTooLarge):
        return HTTPException(status_code=413, detail=str(exc))
    if isinstance(exc, (SkillError, storage.UnknownWorkflowType)):
        return HTTPException(status_code=422, detail=str(exc))
    if isinstance(exc, (OSError, psycopg.Error)):
        logger.error('Skill storage failed', exc_info=True)
        return HTTPException(status_code=503, detail=STORAGE_UNAVAILABLE)
    logger.exception('Skill request failed')
    return HTTPException(status_code=503, detail=STORAGE_UNAVAILABLE)


async def _require_permission(user: dict, permission: str) -> None:
    try:
        # By the database rather than the token's own claim, like the settings.
        row = await auth_storage.get_user_by_id(user['id'])
        if row is None:
            raise HTTPException(status_code=401, detail='Sign in to continue.',
                                headers={'WWW-Authenticate': 'Bearer'})
        if row.get('is_admin'):
            return
        granted = await auth_storage.get_permissions(row['id'])
    except (OSError, psycopg.Error) as exc:
        raise _error(exc) from exc
    if permission not in granted:
        raise HTTPException(status_code=403,
                            detail=f"You do not have the '{permission}' permission. "
                                   'Ask an administrator to grant it.')


async def _bounded_body(request: Request) -> bytes:
    """The request body, refused with 413 once it is larger than an upload may be."""
    limit = MAX_UPLOAD_BYTES + FORM_OVERHEAD_BYTES
    content_length = request.headers.get('content-length')
    if content_length:
        try:
            if int(content_length) > limit:
                raise HTTPException(status_code=413, detail=TOO_LARGE)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail='Invalid content length.') from exc
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise HTTPException(status_code=413, detail=TOO_LARGE)
        chunks.append(chunk)
    return b''.join(chunks)


def _stages(values: Any) -> list[str]:
    if values is None:
        return []
    if not isinstance(values, list) or not all(isinstance(item, str) for item in values):
        raise HTTPException(status_code=422, detail='workflow_types: must be a list of '
                            'workflow types.')
    return [item.strip() for item in values if item.strip()]


async def _upload(request: Request) -> tuple[ParsedSkill, list[str]]:
    """The uploaded skill, validated, and its selected stages."""
    media_type = request.headers.get('content-type', '').split(';', 1)[0].strip().lower()
    if media_type not in ('multipart/form-data', 'application/json'):
        raise HTTPException(status_code=415,
                            detail='Upload the skill as multipart form data.')
    body = await _bounded_body(request)
    if media_type == 'application/json':
        # A client without multipart support may send SKILL.md's text as `file`.
        try:
            data = json.loads(body or b'null')
        except ValueError as exc:
            raise HTTPException(status_code=422, detail='The body is not valid JSON.') from exc
        if not isinstance(data, dict) or not isinstance(data.get('file'), str):
            raise HTTPException(status_code=422, detail='file: a SKILL.md or .zip is required.')
        stages = _stages(data.get('workflow_types'))
        return parse_upload('SKILL.md', data['file'].encode('utf-8')), stages
    # The form is parsed from the bounded body read above.
    request._body = body  # noqa: SLF001 - Starlette's own cache of the read body
    try:
        form = await request.form(max_files=1, max_fields=50,
                                  max_part_size=MAX_UPLOAD_BYTES + FORM_OVERHEAD_BYTES)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - a malformed form is the client's error
        raise HTTPException(status_code=422, detail='The form data cannot be read.') from exc
    try:
        files = form.getlist('file')
        if len(files) != 1 or not isinstance(files[0], UploadFile):
            raise HTTPException(status_code=422,
                                detail='file: upload one .zip of the skill folder or SKILL.md.')
        upload = files[0]
        stages = []
        for value in form.getlist('workflow_types'):
            if not isinstance(value, str):
                raise HTTPException(status_code=422,
                                    detail='workflow_types: must be text fields.')
            # One field per type; a comma-separated or JSON list is accepted as well.
            text = value.strip()
            if text.startswith('['):
                try:
                    stages += _stages(json.loads(text))
                except ValueError as exc:
                    raise HTTPException(status_code=422,
                                        detail='workflow_types: not a valid list.') from exc
            else:
                stages += [item.strip() for item in text.split(',') if item.strip()]
        data = await upload.read(MAX_UPLOAD_BYTES + 1)
        return parse_upload(upload.filename, data), stages
    finally:
        await form.close()


@router.get('')
async def list_global_skills() -> list[dict[str, Any]]:
    try:
        return await storage.list_skills()
    except Exception as exc:
        raise _error(exc) from exc


@router.post('', status_code=201, openapi_extra=UPLOAD_SCHEMA)
async def upload_global_skill(request: Request, user: dict = Depends(require_user)):
    await _require_permission(user, "skills.manage")
    try:
        skill, stages = await _upload(request)
        return await storage.create_skill(skill, stages)
    except Exception as exc:
        raise _error(exc) from exc


@router.put('/{skill_id}', openapi_extra=UPLOAD_SCHEMA)
async def replace_global_skill(skill_id: str, request: Request,
                               user: dict = Depends(require_user)):
    await _require_permission(user, "skills.manage")
    try:
        skill, stages = await _upload(request)
        return await storage.replace_skill(skill_id, skill, stages)
    except Exception as exc:
        raise _error(exc) from exc


@router.patch('/{skill_id}')
async def change_global_skill_stages(skill_id: str, body: Any = Body(...),
                                     user: dict = Depends(require_user)):
    await _require_permission(user, "skills.manage")
    try:
        try:
            stages = StagesInput.model_validate(body)
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=validation_detail(exc.errors())) from None
        return await storage.set_stages(skill_id, stages.workflow_types)
    except Exception as exc:
        raise _error(exc) from exc


@router.delete('/{skill_id}', status_code=204)
async def delete_global_skill(skill_id: str, user: dict = Depends(require_user)):
    await _require_permission(user, "skills.manage")
    try:
        await storage.delete_skill(skill_id)
    except Exception as exc:
        raise _error(exc) from exc
    return Response(status_code=204)
