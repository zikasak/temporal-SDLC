"""Approvals of the runner code of a repository's surfaces, kept in PostgreSQL (TR-32).

One row per repository, surface, digest and place it was seen: the base branch, or a
delivery's branch that changes runner code. The administrator decides on a digest; the
decision applies to the digest wherever it was seen, since the files are the same. Any
change of a surface's runner files is a new digest, so the earlier approval no longer
applies to it, while the other surfaces keep theirs.
"""

from typing import Any

import psycopg
from psycopg.rows import DictRow
from psycopg.types.json import Jsonb

from app.db import connect

STATUSES = ('pending', 'approved', 'rejected')
SOURCES = ('base_branch', 'delivery_branch')
DIGEST_LENGTH = 64


class NotFound(LookupError):
    """No such repository, surface or digest."""


class NotCurrent(Exception):
    """The digest is no longer its surface's current one: its runner files changed."""


class Invalid(ValueError):
    pass


async def ensure_schema() -> None:
    async with await connect() as conn:
        await conn.execute("CREATE SCHEMA IF NOT EXISTS app")
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS app.surface_approvals (
                id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                full_name text NOT NULL,
                surface text NOT NULL,
                kind text NOT NULL,
                description text NOT NULL DEFAULT '',
                digest text NOT NULL,
                status text NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'approved', 'rejected')),
                source text NOT NULL CHECK (source IN ('base_branch', 'delivery_branch')),
                branch text NOT NULL,
                delivery_workflow_id text NOT NULL DEFAULT '',
                pull_request integer,
                diff text NOT NULL DEFAULT '',
                files jsonb NOT NULL DEFAULT '{}'::jsonb,
                decided_by text,
                decided_at timestamptz,
                rejection_notice text,
                rejection_notice_url text,
                seen_at timestamptz NOT NULL DEFAULT now(),
                touched_at timestamptz NOT NULL DEFAULT clock_timestamp()
            )
        """)
        # A base-branch row is identified by its branch too: each base branch has its own
        # current digest.
        await conn.execute("DROP INDEX IF EXISTS app.surface_approvals_seen")
        await conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS surface_approvals_seen_branch
            ON app.surface_approvals
                (lower(full_name), surface, digest, source, delivery_workflow_id,
                 (CASE WHEN source = 'base_branch' THEN branch ELSE '' END))
        """)
        await conn.execute("""
            CREATE INDEX IF NOT EXISTS surface_approvals_surface
            ON app.surface_approvals (lower(full_name), surface, id DESC)
        """)


# A row is the current one of its surface when no later row of the same repository, surface,
# source and delivery exists (for a base-branch row, on the same branch): the runner files of
# that branch have not changed since.
_VIEW = """
    SELECT a.*, NOT EXISTS (
        SELECT 1 FROM app.surface_approvals later
        WHERE lower(later.full_name) = lower(a.full_name) AND later.surface = a.surface
          AND later.source = a.source AND later.delivery_workflow_id = a.delivery_workflow_id
          AND (a.source <> 'base_branch' OR later.branch = a.branch)
          AND (later.touched_at, later.id) > (a.touched_at, a.id)
    ) AS is_current
    FROM app.surface_approvals a
"""


def view(row: dict[str, Any]) -> dict[str, Any]:
    """A row as the API's SurfaceApproval, without what is not returned."""
    return {
        'repository': row['full_name'], 'surface': row['surface'], 'kind': row['kind'],
        'description': row['description'] or None, 'digest': row['digest'],
        'status': row['status'], 'current': bool(row['is_current']), 'source': row['source'],
        'branch': row['branch'], 'delivery_workflow_id': row['delivery_workflow_id'] or None,
        'diff': row['diff'] or None, 'decided_by': row['decided_by'],
        'decided_at': row['decided_at'].isoformat() if row['decided_at'] else None,
        'rejection_notice': row['rejection_notice'],
        'rejection_notice_url': row['rejection_notice_url'],
        'seen_at': row['seen_at'].isoformat(),
    }


async def list_rows(repository: str | None = None,
                    status: str | None = None) -> list[dict[str, Any]]:
    """Every recorded digest, newest first within each repository."""
    if status is not None and status not in STATUSES:
        raise Invalid('status: must be pending, approved or rejected.')
    clauses, params = [], []
    if repository is not None:
        clauses.append('lower(full_name) = lower(%s)')
        params.append(repository)
    if status is not None:
        clauses.append('status = %s')
        params.append(status)
    where = f'WHERE {" AND ".join(clauses)}' if clauses else ''
    async with await connect() as conn:
        cursor = await conn.execute(
            f"SELECT * FROM ({_VIEW}) v {where} ORDER BY lower(full_name), seen_at DESC, id DESC",
            params)
        return list(await cursor.fetchall())


async def _latest_decision(conn: psycopg.AsyncConnection[DictRow], full_name: str,
                           surface: str, digest: str) -> dict[str, Any] | None:
    cursor = await conn.execute(
        "SELECT status, decided_by, decided_at, rejection_notice, rejection_notice_url "
        "FROM app.surface_approvals "
        "WHERE lower(full_name) = lower(%s) AND surface = %s AND digest = %s "
        "AND status <> 'pending' ORDER BY decided_at DESC, id DESC LIMIT 1",
        (full_name, surface, digest))
    return await cursor.fetchone()


async def record_seen(*, full_name: str, surface: str, kind: str, description: str,
                      digest: str, source: str, branch: str, files: dict[str, str],
                      diff: str | None = None, delivery_workflow_id: str | None = None,
                      pull_request: int | None = None) -> dict[str, Any]:
    """Record a digest seen on a base branch or on a waiting delivery's branch, with the
    diff of its runner files against the last approved version (computed from `files` when
    not given). One already recorded for the same place is kept. A digest that was decided
    before, wherever it was seen, starts with that decision."""
    from app.surfaces.digest import diff as diff_of

    if source not in SOURCES:
        raise Invalid('source: must be base_branch or delivery_branch.')
    if source == 'delivery_branch' and not delivery_workflow_id:
        raise Invalid('A delivery branch digest names its delivery.')
    delivery = delivery_workflow_id or ''
    async with await connect() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))",
                               (f"surface:{full_name.lower()}:{surface}",))
            cursor = await conn.execute(
                "SELECT id FROM app.surface_approvals WHERE lower(full_name) = lower(%s) "
                "AND surface = %s AND digest = %s AND source = %s AND delivery_workflow_id = %s "
                "AND (source <> 'base_branch' OR branch = %s)",
                (full_name, surface, digest, source, delivery, branch))
            existing = await cursor.fetchone()
            if existing:
                # Seen again: it is the current one again if another digest followed it.
                await conn.execute(
                    "UPDATE app.surface_approvals SET touched_at = clock_timestamp(), "
                    "pull_request = COALESCE(%s, pull_request) WHERE id = %s",
                    (pull_request, existing['id']))
                row_id = existing['id']
            else:
                cursor = await conn.execute(
                    "SELECT files FROM app.surface_approvals WHERE lower(full_name) = "
                    "lower(%s) AND surface = %s AND status = 'approved' "
                    "ORDER BY decided_at DESC, id DESC LIMIT 1", (full_name, surface))
                approved = await cursor.fetchone()
                decided = await _latest_decision(conn, full_name, surface, digest)
                # A rejection carries how the repository was told of it.
                rejected = decided if decided and decided['status'] == 'rejected' else None
                text = diff if diff is not None else diff_of(
                    approved['files'] if approved else None, files)
                cursor = await conn.execute(
                    "INSERT INTO app.surface_approvals (full_name, surface, kind, description,"
                    " digest, status, source, branch, delivery_workflow_id, pull_request,"
                    " diff, files, decided_by, decided_at, rejection_notice,"
                    " rejection_notice_url) VALUES "
                    "(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                    "RETURNING id",
                    (full_name, surface, kind, description, digest,
                     decided['status'] if decided else 'pending', source, branch, delivery,
                     pull_request, text, Jsonb(files),
                     decided['decided_by'] if decided else None,
                     decided['decided_at'] if decided else None,
                     rejected['rejection_notice'] if rejected else None,
                     rejected['rejection_notice_url'] if rejected else None))
                row_id = (await cursor.fetchone())['id']  # type: ignore[index]
        cursor = await conn.execute(f"SELECT * FROM ({_VIEW}) v WHERE id = %s", (row_id,))
        return await cursor.fetchone()  # type: ignore[return-value]


async def is_approved(full_name: str, surface: str, digest: str) -> bool:
    """Whether the surface's runner code with this digest is approved: its latest
    decision, wherever it was seen, is an approval."""
    async with await connect() as conn:
        decided = await _latest_decision(conn, full_name, surface, digest)
    return bool(decided and decided['status'] == 'approved')


async def approved_surfaces(full_name: str, digests: dict[str, str]) -> set[str]:
    """Which of the surfaces, by name with their current digest, are approved."""
    return {name for name, digest in digests.items() if await is_approved(full_name, name, digest)}


async def decide(full_name: str, surface: str, digest: str, decision: str,
                 login: str) -> tuple[dict[str, Any], bool, list[dict[str, Any]]]:
    """Record the administrator's decision on a digest, replacing an earlier one. The row
    returned is the digest's most recently seen one; the flag says whether the decision
    changed anything (the same decision again changes nothing); the list holds every
    current row of the digest, wherever it was seen, with the decision applied. Raises NotFound for an
    unknown repository, surface or digest and NotCurrent when the runner files changed
    since."""
    if decision not in ('approve', 'reject'):
        raise Invalid('decision: must be approve or reject.')
    status = 'approved' if decision == 'approve' else 'rejected'
    async with await connect() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))",
                               (f"surface:{full_name.lower()}:{surface}",))
            cursor = await conn.execute(
                f"SELECT * FROM ({_VIEW}) v WHERE lower(full_name) = lower(%s) "
                "AND surface = %s AND digest = %s ORDER BY seen_at DESC, id DESC",
                (full_name, surface, digest))
            rows = await cursor.fetchall()
            if not rows:
                raise NotFound('No such repository, surface or digest.')
            current = [row for row in rows if row['is_current']]
            if not current:
                raise NotCurrent('The surface\'s runner files changed since this digest.')
            changed = any(row['status'] != status for row in current)
            if changed:
                await conn.execute(
                    "UPDATE app.surface_approvals SET status = %s, decided_by = %s, "
                    "decided_at = now(), rejection_notice = NULL, rejection_notice_url = NULL "
                    "WHERE id = ANY(%s)", (status, login, [row['id'] for row in current]))
            cursor = await conn.execute(
                f"SELECT * FROM ({_VIEW}) v WHERE id = ANY(%s) "
                "ORDER BY seen_at DESC, id DESC", ([row['id'] for row in current],))
            decided_rows = list(await cursor.fetchall())
            return decided_rows[0], changed, decided_rows


async def set_rejection_notice(row_id: int, notice: str, url: str | None) -> dict[str, Any]:
    async with await connect() as conn:
        await conn.execute(
            "UPDATE app.surface_approvals SET rejection_notice = %s, rejection_notice_url = %s "
            "WHERE id = %s", (notice, url, row_id))
        cursor = await conn.execute(f"SELECT * FROM ({_VIEW}) v WHERE id = %s", (row_id,))
        return await cursor.fetchone()  # type: ignore[return-value]


async def delivery_rows(delivery_workflow_id: str) -> list[dict[str, Any]]:
    """The branch digests of the surfaces a delivery changed the runner code of."""
    async with await connect() as conn:
        cursor = await conn.execute(
            f"SELECT * FROM ({_VIEW}) v WHERE delivery_workflow_id = %s AND is_current "
            "ORDER BY surface", (delivery_workflow_id,))
        return list(await cursor.fetchall())
