"""What links a chat branch to the requirements session it started, in PostgreSQL.

- The head of a chat session is the latest ordinary request started in it, which the
  requirements interview of the branch is prepared after.
- A requirements session started from a chat branch claims the branch: one live claim per
  chat session (its `claim_id`). The forks of the session carry the claim's ID, so that
  the chat can link to them and each of them can link back to the chat.
"""

import uuid
from datetime import datetime
from typing import Any

import psycopg

from app.db import connect


async def ensure_schema() -> None:
    async with await connect() as conn:
        await conn.execute("CREATE SCHEMA IF NOT EXISTS app")
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS app.chat_branch_heads (
                chat_session_id text PRIMARY KEY,
                request_id text NOT NULL,
                updated_at timestamptz NOT NULL DEFAULT now()
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS app.chat_requirement_sessions (
                session_id text PRIMARY KEY,
                task_flow_id text,
                chat_session_id text NOT NULL,
                request_id text NOT NULL,
                claim_id text NOT NULL,
                parent_session_id text,
                pending boolean NOT NULL DEFAULT false,
                created_at timestamptz NOT NULL DEFAULT now(),
                released_at timestamptz
            )
        """)
        await conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS chat_requirement_live_claim
            ON app.chat_requirement_sessions (chat_session_id)
            WHERE parent_session_id IS NULL AND released_at IS NULL
        """)
        await conn.execute("""
            CREATE INDEX IF NOT EXISTS chat_requirement_claim
            ON app.chat_requirement_sessions (claim_id)
        """)


async def set_head(chat_session_id: str, request_id: str) -> None:
    """Record `request_id` as the latest ordinary request of the chat session."""
    async with await connect() as conn:
        await conn.execute(
            "INSERT INTO app.chat_branch_heads (chat_session_id, request_id) VALUES (%s, %s) "
            "ON CONFLICT (chat_session_id) DO UPDATE SET request_id = EXCLUDED.request_id, "
            "updated_at = now()", (chat_session_id, request_id))


async def head(chat_session_id: str) -> str | None:
    async with await connect() as conn:
        cursor = await conn.execute(
            "SELECT request_id FROM app.chat_branch_heads WHERE chat_session_id = %s",
            (chat_session_id,))
        row = await cursor.fetchone()
    return row["request_id"] if row else None


async def claim(chat_session_id: str, request_id: str) -> str | None:
    """Claim the chat session for a requirements session about to start: the pending
    claim's token, or None while another live claim holds the session."""
    token = f"pending-{uuid.uuid4().hex}"
    try:
        async with await connect() as conn:
            await conn.execute(
                "INSERT INTO app.chat_requirement_sessions (session_id, chat_session_id, "
                "request_id, claim_id, pending) VALUES (%s, %s, %s, %s, true)",
                (token, chat_session_id, request_id, uuid.uuid4().hex))
    except psycopg.errors.UniqueViolation:
        return None
    return token


async def complete(token: str, session_id: str, task_flow_id: str | None) -> None:
    """The pending claim `token` is held by the started session."""
    async with await connect() as conn:
        await conn.execute(
            "UPDATE app.chat_requirement_sessions SET session_id = %s, task_flow_id = %s, "
            "pending = false WHERE session_id = %s", (session_id, task_flow_id, token))


async def delete(session_id: str) -> None:
    """Drop a claim whose start failed."""
    async with await connect() as conn:
        await conn.execute(
            "DELETE FROM app.chat_requirement_sessions WHERE session_id = %s", (session_id,))


async def release(session_id: str) -> None:
    """Release the branch from the session, such as once its task flow was cancelled."""
    async with await connect() as conn:
        await conn.execute(
            "UPDATE app.chat_requirement_sessions SET released_at = now() "
            "WHERE session_id = %s AND released_at IS NULL", (session_id,))


async def origin(chat_session_id: str) -> dict[str, Any] | None:
    """The unreleased session the chat session started, pending or running."""
    async with await connect() as conn:
        cursor = await conn.execute(
            "SELECT * FROM app.chat_requirement_sessions WHERE chat_session_id = %s "
            "AND parent_session_id IS NULL AND released_at IS NULL", (chat_session_id,))
        return await cursor.fetchone()


async def add_fork(session_id: str, task_flow_id: str | None, parent_session_id: str) -> bool:
    """Record `session_id` as a fork of `parent_session_id`, when that one was started
    from a chat or is a fork of such a session."""
    async with await connect() as conn:
        cursor = await conn.execute(
            "SELECT chat_session_id, request_id, claim_id FROM app.chat_requirement_sessions "
            "WHERE session_id = %s", (parent_session_id,))
        parent = await cursor.fetchone()
        if parent is None:
            return False
        await conn.execute(
            "INSERT INTO app.chat_requirement_sessions (session_id, task_flow_id, "
            "chat_session_id, request_id, claim_id, parent_session_id) "
            "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (session_id) DO NOTHING",
            (session_id, task_flow_id, parent["chat_session_id"], parent["request_id"],
             parent["claim_id"], parent_session_id))
    return True


async def forks(claim_id: str) -> list[dict[str, Any]]:
    """Every fork, and fork of a fork, of the claim's session, oldest first."""
    async with await connect() as conn:
        cursor = await conn.execute(
            "SELECT session_id, task_flow_id FROM app.chat_requirement_sessions "
            "WHERE claim_id = %s AND parent_session_id IS NOT NULL "
            "ORDER BY created_at, session_id", (claim_id,))
        return list(await cursor.fetchall())


async def of_session(session_id: str) -> dict[str, Any] | None:
    """The record of a requirements session started from a chat or forked from one."""
    async with await connect() as conn:
        cursor = await conn.execute(
            "SELECT * FROM app.chat_requirement_sessions WHERE session_id = %s",
            (session_id,))
        return await cursor.fetchone()


def age_seconds(moment: datetime) -> float:
    return (datetime.now(moment.tzinfo) - moment).total_seconds()


async def delete_flow(session_ids: list[str], task_flow_id: str) -> None:
    """Delete the claims of the requirements sessions of a deleted task flow, which frees
    the chat branch to start another; the forks of those sessions keep theirs."""
    async with await connect() as conn:
        await conn.execute(
            "DELETE FROM app.chat_requirement_sessions "
            "WHERE session_id = ANY(%s) OR task_flow_id = %s", (session_ids, task_flow_id))
