"""Global skills in the document storage: their files on disk under DOCUMENT_STORAGE_DIR
and their name, description and selected stages in PostgreSQL. They never expire; a
replacement or a deletion removes the skill's previous files."""
import logging
import shutil
import uuid
from collections.abc import Sequence
from pathlib import Path, PurePosixPath
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from app.asyncio_utils import run_sync
from app.config import DOCUMENT_STORAGE_DIR
from app.db import connect
from app.settings.models import WORKFLOW_LABELS
from app.skills.files import Skill
from app.skills.uploads import ParsedSkill

logger = logging.getLogger(__name__)

SKILLS_DIR = DOCUMENT_STORAGE_DIR / 'skills'


class SkillNotFound(Exception):
    pass


class SkillConflict(Exception):
    pass


class UnknownWorkflowType(ValueError):
    pass


async def ensure_schema() -> None:
    await run_sync(SKILLS_DIR.mkdir, parents=True, exist_ok=True)
    async with await connect() as conn:
        await conn.execute('CREATE SCHEMA IF NOT EXISTS app')
        await conn.execute('''
            CREATE TABLE IF NOT EXISTS app.global_skills (
                id uuid PRIMARY KEY,
                name text NOT NULL UNIQUE,
                description text NOT NULL,
                workflow_types jsonb NOT NULL DEFAULT '[]'::jsonb,
                files jsonb NOT NULL,
                storage_name text NOT NULL UNIQUE,
                created_at timestamptz NOT NULL DEFAULT now(),
                updated_at timestamptz NOT NULL DEFAULT now()
            )
        ''')


def checked_workflow_types(values: Sequence[str]) -> list[str]:
    """The selected stages, each once, in the order of the workflow types; an unknown one
    raises UnknownWorkflowType."""
    unknown = [value for value in values if value not in WORKFLOW_LABELS]
    if unknown:
        raise UnknownWorkflowType(
            f'Unknown workflow type: {", ".join(sorted(set(unknown)))}. Choose from '
            f'{", ".join(WORKFLOW_LABELS)}.')
    return [workflow for workflow in WORKFLOW_LABELS if workflow in set(values)]


def _folder(storage_name: str) -> Path:
    return SKILLS_DIR / storage_name


def _skill_id(value: str) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except (ValueError, TypeError, AttributeError) as exc:
        raise SkillNotFound('Skill not found') from exc


def _view(row: dict[str, Any]) -> dict[str, Any]:
    return {'skill_id': str(row['id']), 'name': row['name'],
            'description': row['description'],
            'workflow_types': list(row['workflow_types'] or []),
            'files': list(row['files'] or []),
            'created_at': row['created_at'].isoformat(),
            'updated_at': row['updated_at'].isoformat()}


def _write_files(skill: ParsedSkill) -> str:
    """Write the skill's files into a new folder; its storage name."""
    storage_name = uuid.uuid4().hex
    folder = _folder(storage_name)
    folder.mkdir(parents=True)
    try:
        for relative, content in skill.files.items():
            target = folder.joinpath(*PurePosixPath(relative).parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    return storage_name


def _file_list(skill: ParsedSkill) -> list[str]:
    return sorted(skill.files, key=lambda item: (item != 'SKILL.md', item))


async def _remove(storage_name: str | None) -> None:
    if storage_name:
        await run_sync(shutil.rmtree, _folder(storage_name), ignore_errors=True)


async def list_skills() -> list[dict[str, Any]]:
    async with await connect() as conn:
        rows = await (await conn.execute(
            'SELECT * FROM app.global_skills ORDER BY name, id')).fetchall()
    return [_view(row) for row in rows]


async def create_skill(skill: ParsedSkill, workflow_types: Sequence[str]) -> dict[str, Any]:
    stages = checked_workflow_types(workflow_types)
    storage_name = await run_sync(_write_files, skill)
    try:
        async with await connect() as conn:
            async with conn.transaction():
                taken = await (await conn.execute(
                    'SELECT 1 FROM app.global_skills WHERE name = %s',
                    (skill.name,))).fetchone()
                if taken:
                    raise SkillConflict(
                        f'A global skill named {skill.name!r} already exists; replace it '
                        'instead.')
                row = await (await conn.execute('''
                    INSERT INTO app.global_skills
                        (id, name, description, workflow_types, files, storage_name)
                    VALUES (%s, %s, %s, %s, %s, %s) RETURNING *
                ''', (uuid.uuid4(), skill.name, skill.description, Jsonb(stages),
                      Jsonb(_file_list(skill)), storage_name))).fetchone()
    except psycopg.errors.UniqueViolation as exc:
        await _remove(storage_name)
        raise SkillConflict(f'A global skill named {skill.name!r} already exists; replace '
                            'it instead.') from exc
    except BaseException:
        await _remove(storage_name)
        raise
    assert row is not None
    logger.info('Added the global skill %s', skill.name)
    return _view(row)


async def replace_skill(skill_id: str, skill: ParsedSkill,
                        workflow_types: Sequence[str]) -> dict[str, Any]:
    """Replace the skill's files, name, description and stages in one transaction; the
    previous files are removed once it is saved."""
    key = _skill_id(skill_id)
    stages = checked_workflow_types(workflow_types)
    storage_name = await run_sync(_write_files, skill)
    try:
        async with await connect() as conn:
            async with conn.transaction():
                current = await (await conn.execute(
                    'SELECT storage_name FROM app.global_skills WHERE id = %s FOR UPDATE',
                    (key,))).fetchone()
                if current is None:
                    raise SkillNotFound('Skill not found')
                taken = await (await conn.execute(
                    'SELECT 1 FROM app.global_skills WHERE name = %s AND id <> %s',
                    (skill.name, key))).fetchone()
                if taken:
                    raise SkillConflict(
                        f'Another global skill is already named {skill.name!r}.')
                row = await (await conn.execute('''
                    UPDATE app.global_skills SET name = %s, description = %s,
                        workflow_types = %s, files = %s, storage_name = %s,
                        updated_at = now()
                    WHERE id = %s RETURNING *
                ''', (skill.name, skill.description, Jsonb(stages),
                      Jsonb(_file_list(skill)), storage_name, key))).fetchone()
    except psycopg.errors.UniqueViolation as exc:
        await _remove(storage_name)
        raise SkillConflict(f'Another global skill is already named {skill.name!r}.') from exc
    except BaseException:
        await _remove(storage_name)
        raise
    assert row is not None
    await _remove(current['storage_name'])
    logger.info('Replaced the global skill %s', skill.name)
    return _view(row)


async def set_stages(skill_id: str, workflow_types: Sequence[str]) -> dict[str, Any]:
    key = _skill_id(skill_id)
    stages = checked_workflow_types(workflow_types)
    async with await connect() as conn:
        row = await (await conn.execute('''
            UPDATE app.global_skills SET workflow_types = %s, updated_at = now()
            WHERE id = %s RETURNING *
        ''', (Jsonb(stages), key))).fetchone()
    if row is None:
        raise SkillNotFound('Skill not found')
    return _view(row)


async def delete_skill(skill_id: str) -> None:
    key = _skill_id(skill_id)
    async with await connect() as conn:
        row = await (await conn.execute(
            'DELETE FROM app.global_skills WHERE id = %s RETURNING name, storage_name',
            (key,))).fetchone()
    if row is None:
        raise SkillNotFound('Skill not found')
    await _remove(row['storage_name'])
    logger.info('Deleted the global skill %s', row['name'])


async def skills_for(workflow_type: str) -> list[Skill]:
    """The global skills selected for `workflow_type` whose files are on disk."""
    async with await connect() as conn:
        rows = await (await conn.execute(
            'SELECT name, description, storage_name FROM app.global_skills '
            'WHERE workflow_types ? %s ORDER BY name', (workflow_type,))).fetchall()
    found = []
    for row in rows:
        folder = _folder(row['storage_name'])
        if await run_sync(folder.is_dir):
            found.append(Skill(row['name'], row['description'], folder, 'global'))
        else:
            logger.warning('The files of the global skill %s are missing', row['name'])
    return found
