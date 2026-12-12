"""The provider model lists kept in PostgreSQL, each with the time of its last successful
discovery. The Settings tab shows them from here at once; discovery refreshes them.

Only a successful discovery replaces a stored list. A failed one leaves the list as it is
and records its error next to it, until a later discovery succeeds."""
from datetime import datetime, timezone
from typing import Any

from psycopg.types.json import Jsonb

from app.config import PROVIDER_LISTS_MAX_AGE_SECONDS
from app.db import connect
from app.settings.endpoint import DEFAULT_LABEL, StoredEndpoint
from app.settings.providers import PROVIDERS, ModelOption, ProviderOptions


async def ensure_schema(conn) -> None:
    await conn.execute('''
        CREATE TABLE IF NOT EXISTS app.provider_lists (
            adapter text PRIMARY KEY,
            -- Null while no discovery of the provider has succeeded.
            models jsonb,
            hint text,
            refreshed_at timestamptz,
            -- The error of the last failed discovery, cleared by the next success.
            error text
        )
    ''')


async def _read() -> dict[str, dict[str, Any]]:
    async with await connect() as conn:
        rows = await (await conn.execute(
            'SELECT adapter, models, hint, refreshed_at, error FROM app.provider_lists')).fetchall()
    return {row['adapter']: row for row in rows}


def _label(adapter: str, endpoint: StoredEndpoint | None) -> str:
    if adapter == 'openai':
        return (endpoint.display_name if endpoint else None) or DEFAULT_LABEL
    return PROVIDERS[adapter][0]


def _stale(row: dict[str, Any] | None, now: datetime) -> bool:
    if row is None or row['models'] is None or row['refreshed_at'] is None:
        return True
    return (now - row['refreshed_at']).total_seconds() > PROVIDER_LISTS_MAX_AGE_SECONDS


def offered(endpoint: StoredEndpoint | None) -> list[str]:
    """The adapters whose lists are kept: openai only while an endpoint is saved."""
    return [adapter for adapter in PROVIDERS if adapter != 'openai' or endpoint is not None]


def _options(adapter: str, row: dict[str, Any] | None, endpoint: StoredEndpoint | None,
             now: datetime) -> ProviderOptions:
    stored = row is not None and row['models'] is not None
    return ProviderOptions(
        label=_label(adapter, endpoint),
        models=[ModelOption.model_validate(item) for item in row['models']] if stored else [],
        error=row['error'] if row else None,
        hint=row['hint'] if stored else None,
        refreshed_at=row['refreshed_at'].isoformat() if stored and row['refreshed_at'] else None,
        stale=_stale(row, now))


async def get_options(endpoint: StoredEndpoint | None) -> dict[str, ProviderOptions]:
    """The stored provider lists, without any discovery. A provider with no stored list
    has no models and is stale."""
    rows = await _read()
    now = datetime.now(timezone.utc)
    return {adapter: _options(adapter, rows.get(adapter), endpoint, now)
            for adapter in offered(endpoint)}


async def stale_adapters(endpoint: StoredEndpoint | None) -> list[str]:
    """The offered adapters with no stored list or a list older than the maximum age."""
    rows = await _read()
    now = datetime.now(timezone.utc)
    return [adapter for adapter in offered(endpoint) if _stale(rows.get(adapter), now)]


async def save_discovered(discovered: dict[str, ProviderOptions]) -> None:
    """Store the results of a discovery: a success replaces the list and its time, a
    failure (an error) only records the error beside the list already stored, if any."""
    async with await connect() as conn:
        async with conn.transaction():
            for adapter, options in discovered.items():
                if options.error:
                    await conn.execute('''
                        INSERT INTO app.provider_lists (adapter, error) VALUES (%s, %s)
                        ON CONFLICT (adapter) DO UPDATE SET error = EXCLUDED.error
                    ''', (adapter, options.error))
                else:
                    await conn.execute('''
                        INSERT INTO app.provider_lists (adapter, models, hint, refreshed_at, error)
                        VALUES (%s, %s, %s, now(), NULL)
                        ON CONFLICT (adapter) DO UPDATE SET models = EXCLUDED.models,
                            hint = EXCLUDED.hint, refreshed_at = EXCLUDED.refreshed_at,
                            error = NULL
                    ''', (adapter, Jsonb([model.model_dump() for model in options.models]),
                          options.hint))


async def discard(adapter: str) -> None:
    """Forget a stored list, such as the openai one after its endpoint was removed or
    changed: it described another endpoint."""
    async with await connect() as conn:
        await conn.execute('DELETE FROM app.provider_lists WHERE adapter = %s', (adapter,))
