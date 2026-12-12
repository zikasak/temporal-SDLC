from dataclasses import dataclass
async def get_stored() -> StoredRegistry | None:
    """The saved build cache registry, None while none is saved."""
    ...
@dataclass(frozen=True)
class StoredRegistry:
    address: str
    insecure: bool
    username: str | None
    encrypted_password: bytes | None

from app.db import connect as connect

from typing import Any
def view(stored: StoredRegistry | None) -> dict[str, Any]:
    ...
