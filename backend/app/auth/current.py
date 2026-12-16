"""The user whose request is being served, for what a request starts to record."""

from contextvars import ContextVar

# Set by the sign-in check of every authenticated request (require_user); None outside a
# request, such as in a webhook delivery or a background task, which no user started.
current_user_id: ContextVar[int | None] = ContextVar("current_user_id", default=None)
