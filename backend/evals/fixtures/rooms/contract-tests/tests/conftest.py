import os
import uuid

import httpx
import pytest


@pytest.fixture
def client():
    with httpx.Client(base_url=os.environ['SERVICE_BASE_URL'], timeout=10) as http:
        yield http


@pytest.fixture
def make_room(client):
    """A new room of its own, so no test depends on another's data."""
    def make(name: str | None = None, capacity: int = 4) -> dict:
        response = client.post('/rooms', json={'name': name or f'room-{uuid.uuid4().hex[:8]}',
                                               'capacity': capacity})
        return response.json()
    return make
