async def first_user_id() -> int | None:
    """The id of the first account (the administrator), None while there is none."""
    ...

from app.db import connect as connect
