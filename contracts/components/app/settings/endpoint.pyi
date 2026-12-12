from dataclasses import dataclass
async def get_openai_endpoint() -> OpenAIEndpoint | None:
    ...
@dataclass(frozen=True)
class OpenAIEndpoint:
    base_url: str
    api_key: str
    display_name: str | None = None

    @property
    def label(self) -> str:
        ...

async def get_stored_endpoint() -> StoredEndpoint | None:
    """The saved OpenAI endpoint, None while none is saved."""
    ...
@dataclass(frozen=True)
class StoredEndpoint:
    base_url: str
    encrypted_api_key: bytes | None
    display_name: str | None

    @property
    def api_key_set(self) -> bool:
        ...

from app.db import connect as connect

def resolve(stored: StoredEndpoint | None) -> OpenAIEndpoint | None:
    ...

from typing import Any
def view(stored: StoredEndpoint | None, *, admin: bool) -> dict[str, Any]:
    ...
