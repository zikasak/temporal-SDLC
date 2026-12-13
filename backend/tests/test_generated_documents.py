from contextlib import asynccontextmanager
from typing import Any

import pytest
from temporalio.exceptions import ApplicationError

from app.documents import generated
from app.temporal.activities import _save_session_document
from app.tools import document_write
from app.tools.context import ToolContext

SESSION = "api-design-session-" + "0" * 32
# Larger than what the model may write, as a design with some 80 endpoints renders.
LARGE = "x" * (300 * 1024)


class FakeConnection:
    """Stands in for PostgreSQL: no documents yet, and each insert returns its row."""

    def __init__(self) -> None:
        self.inserted: list[tuple[Any, ...]] = []
        self.row: dict[str, Any] | None = None

    async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> "FakeConnection":
        if sql.lstrip().startswith("INSERT"):
            self.inserted.append(params)
            self.row = {"id": params[0], "filename": params[1], "content_type": params[2],
                        "size_bytes": params[3], "revision": 1}
        return self

    async def fetchall(self) -> list[dict[str, Any]]:
        return []

    async def fetchone(self) -> dict[str, Any] | None:
        return self.row


@pytest.fixture
def database(monkeypatch):
    conn = FakeConnection()

    @asynccontextmanager
    async def session():
        yield conn

    async def connect():
        return session()

    monkeypatch.setattr(generated, "connect", connect)
    return conn


async def test_server_rendered_document_may_exceed_the_model_limit(database):
    document = await _save_session_document(SESSION, "openapi.yaml", LARGE)
    assert document["size_bytes"] == len(LARGE) and len(database.inserted) == 1


async def test_model_cannot_write_a_document_that_large(database):
    tools = {tool.name: tool for tool in document_write.build(ToolContext(session_id=SESSION))}
    result = await tools["create_document"].ainvoke({"filename": "notes.md", "content": LARGE})
    assert result == "Document operation failed: The document is 300 KiB, over the 256 KiB limit."
    assert database.inserted == []


async def test_rendered_document_still_has_a_limit(database):
    with pytest.raises(ApplicationError, match=r"^The document is 3\.0 MiB, over the 2\.0 MiB limit\.$"):
        await _save_session_document(SESSION, "openapi.yaml", "x" * (3 * 1024 * 1024))
    assert database.inserted == []
