"""User accounts. A login is a username or an email address, compared case-insensitively.

Each account is a member or an administrator (`is_admin`); administrators have every
permission implicitly. A member has only the permissions granted to them in
app.user_permissions. The first account created is an administrator, and the last
administrator can never be demoted."""

import re
from typing import Any

from app.auth.permissions import is_known
from app.db import connect

# An email address or a plain username; whitespace and control characters never match.
_LOGIN = re.compile(r"[a-z0-9._%+-]+(@[a-z0-9-]+(\.[a-z0-9-]+)+)?")
MAX_LOGIN_LENGTH = 254


class InvalidLogin(ValueError):
    pass


def normalize_login(login: str) -> str:
    login = login.strip().lower()
    if not 3 <= len(login) <= MAX_LOGIN_LENGTH or not _LOGIN.fullmatch(login):
        raise InvalidLogin("Use an email address, or a username of letters, digits "
                           "and . _ % + - (3 to 254 characters).")
    return login


class LastAdminError(Exception):
    """Demoting the only administrator would leave the instance without one."""


class UnknownPermission(Exception):
    pass


async def ensure_schema() -> None:
    async with await connect() as conn:
        await conn.execute("CREATE SCHEMA IF NOT EXISTS app")
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS app.users (
                id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                login text NOT NULL UNIQUE,
                password_hash text NOT NULL,
                created_at timestamptz NOT NULL DEFAULT now(),
                updated_at timestamptz NOT NULL DEFAULT now()
            )
        """)
        # Existing accounts predate roles: the earliest one was the only administrator.
        await conn.execute("ALTER TABLE app.users "
                           "ADD COLUMN IF NOT EXISTS is_admin boolean NOT NULL DEFAULT false")
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS app.user_permissions (
                user_id bigint NOT NULL REFERENCES app.users(id) ON DELETE CASCADE,
                permission text NOT NULL,
                PRIMARY KEY (user_id, permission)
            )
        """)
        # Upgrade path: if no account is an administrator yet (an install predating
        # roles, or one whose administrator was removed), promote the earliest account,
        # so the instance is never left without an administrator.
        await conn.execute("""
            UPDATE app.users SET is_admin = true
            WHERE id = (SELECT id FROM app.users ORDER BY id LIMIT 1)
              AND NOT EXISTS (SELECT 1 FROM app.users WHERE is_admin)
        """)


async def get_user(login: str) -> dict[str, Any] | None:
    async with await connect() as conn:
        cursor = await conn.execute("SELECT * FROM app.users WHERE login = %s", (login,))
        return await cursor.fetchone()


async def first_user_id() -> int | None:
    """The earliest account still present; None without users. Only used to tell
    whether registration of the first account is still open."""
    async with await connect() as conn:
        cursor = await conn.execute("SELECT id FROM app.users ORDER BY id LIMIT 1")
        row = await cursor.fetchone()
        return row["id"] if row else None


async def get_user_by_id(user_id: int) -> dict[str, Any] | None:
    async with await connect() as conn:
        cursor = await conn.execute("SELECT * FROM app.users WHERE id = %s", (user_id,))
        return await cursor.fetchone()


async def get_permissions(user_id: int) -> list[str]:
    """The permissions granted to a user, sorted; administrators need none stored."""
    async with await connect() as conn:
        cursor = await conn.execute(
            "SELECT permission FROM app.user_permissions WHERE user_id = %s ORDER BY permission",
            (user_id,))
        return [row["permission"] for row in await cursor.fetchall()]


async def set_admin(login: str, is_admin: bool) -> dict[str, Any] | None:
    """Promote or demote an account; None when there is no such account.

    Demoting the last administrator raises LastAdminError and changes nothing. The
    table lock makes the count and the update one step, so two administrators cannot
    demote each other at once and leave none."""
    async with await connect() as conn:
        await conn.execute("LOCK TABLE app.users IN EXCLUSIVE MODE")
        cursor = await conn.execute("SELECT * FROM app.users WHERE login = %s", (login,))
        user = await cursor.fetchone()
        if user is None:
            return None
        if is_admin and not user["is_admin"]:
            await conn.execute("UPDATE app.users SET is_admin = true, updated_at = now() "
                               "WHERE login = %s", (login,))
        elif not is_admin and user["is_admin"]:
            admins = await (await conn.execute(
                "SELECT count(*) AS count FROM app.users WHERE is_admin")).fetchone()
            if admins["count"] <= 1:
                raise LastAdminError("The last administrator cannot be demoted.")
            await conn.execute("UPDATE app.users SET is_admin = false, updated_at = now() "
                               "WHERE login = %s", (login,))
        cursor = await conn.execute("SELECT * FROM app.users WHERE login = %s", (login,))
        return await cursor.fetchone()


async def set_permissions(login: str, permissions: list[str]) -> dict[str, Any] | None:
    """Replace the permissions granted to an account with exactly `permissions`;
    None when there is no such account. UnknownPermission for a name outside the
    catalog, which changes nothing."""
    unknown = sorted({permission for permission in permissions if not is_known(permission)})
    if unknown:
        raise UnknownPermission(f"Unknown permission: {', '.join(unknown)}")
    async with await connect() as conn:
        cursor = await conn.execute("SELECT id FROM app.users WHERE login = %s", (login,))
        row = await cursor.fetchone()
        if row is None:
            return None
        await conn.execute("DELETE FROM app.user_permissions WHERE user_id = %s", (row["id"],))
        for permission in dict.fromkeys(permissions):
            await conn.execute("INSERT INTO app.user_permissions (user_id, permission) "
                               "VALUES (%s, %s) ON CONFLICT DO NOTHING", (row["id"], permission))
        cursor = await conn.execute("SELECT * FROM app.users WHERE login = %s", (login,))
        return await cursor.fetchone()


async def create_user(login: str, password_hash: str, *,
                      only_first: bool = False) -> dict[str, Any] | None:
    """Create the user. None when the login is taken or, with only_first, when an account
    already exists."""
    async with await connect() as conn:
        if only_first:
            # Held until commit: concurrent first registrations cannot both see no users.
            await conn.execute("LOCK TABLE app.users IN SHARE ROW EXCLUSIVE MODE")
            if await (await conn.execute("SELECT 1 FROM app.users LIMIT 1")).fetchone():
                return None
        cursor = await conn.execute("""
            INSERT INTO app.users (login, password_hash, is_admin) VALUES (%s, %s, %s)
            ON CONFLICT (login) DO NOTHING
            RETURNING *
        """, (login, password_hash, only_first))
        return await cursor.fetchone()


async def save_user(login: str, password_hash: str) -> bool:
    """Create the user or replace their password; True when the user is new.

    A new account is an administrator when no administrator exists yet, so the
    first account created from the host (after the API has already started, with
    its startup backfill already run) can manage the others. Replacing an
    existing password never changes its role."""
    async with await connect() as conn:
        await conn.execute("LOCK TABLE app.users IN EXCLUSIVE MODE")
        has_admin = await (await conn.execute(
            "SELECT 1 FROM app.users WHERE is_admin LIMIT 1")).fetchone() is not None
        cursor = await conn.execute("""
            INSERT INTO app.users (login, password_hash, is_admin) VALUES (%s, %s, %s)
            ON CONFLICT (login) DO UPDATE SET
                password_hash = EXCLUDED.password_hash, updated_at = now()
            RETURNING created_at = updated_at AS created
        """, (login, password_hash, not has_admin))
        row = await cursor.fetchone()
        assert row is not None  # the upsert returns its row
        return row["created"]


async def remove_user(login: str) -> bool:
    """Remove an account; False when there is no such account.

    Removing the last administrator while another account remains raises
    LastAdminError: the instance would be left with no administrator and
    registration closed. Removing the only account is fine: registration
    reopens for the next first account."""
    async with await connect() as conn:
        await conn.execute("LOCK TABLE app.users IN EXCLUSIVE MODE")
        user = await (await conn.execute(
            "SELECT * FROM app.users WHERE login = %s", (login,))).fetchone()
        if user is None:
            return False
        if user["is_admin"]:
            admins = await (await conn.execute(
                "SELECT count(*) AS count FROM app.users WHERE is_admin")).fetchone()
            others = await (await conn.execute(
                "SELECT count(*) AS count FROM app.users WHERE id <> %s", (user["id"],))).fetchone()
            if admins["count"] <= 1 and others["count"] > 0:
                raise LastAdminError(
                    "The last administrator cannot be removed while other accounts remain; "
                    "promote another account first.")
        cursor = await conn.execute("DELETE FROM app.users WHERE login = %s", (login,))
        return cursor.rowcount > 0


async def list_users() -> list[dict[str, Any]]:
    """Every account with its role and the permissions granted to it, by login."""
    async with await connect() as conn:
        cursor = await conn.execute("""
            SELECT u.id, u.login, u.created_at, u.is_admin,
                   COALESCE(array_agg(p.permission ORDER BY p.permission)
                            FILTER (WHERE p.permission IS NOT NULL), '{}') AS permissions
            FROM app.users AS u
            LEFT JOIN app.user_permissions AS p ON p.user_id = u.id
            GROUP BY u.id ORDER BY u.login
        """)
        return await cursor.fetchall()
