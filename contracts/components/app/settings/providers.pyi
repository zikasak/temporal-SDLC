from app.settings.models import Adapter
from typing import Any, Final
from pydantic import BaseModel
from collections.abc import Iterable
from app.settings.endpoint import OpenAIEndpoint
class ProviderOptions(BaseModel):
    """One provider's selectable models, as GET /settings shows them. `refreshed_at` is the
    UTC time (ISO 8601 string) of the discovery that produced the stored list, None while
    no list is stored for the provider. A provider whose list is shown with an `error` keeps
    its stored models."""
    label: str
    models: list[ModelOption]
    error: str | None = None
    hint: str | None = None
    refreshed_at: str | None = None
class ModelOption(BaseModel):
    """A selectable model: id, label, thinking levels and optional context window."""
    id: str
    label: str
    thinking_levels: list[str]
    context_window: int | None = None
PROVIDERS: Any
async def get_provider_options(adapters: Iterable[Adapter] | None=None, *, endpoint: OpenAIEndpoint | None=None) -> dict[str, ProviderOptions]:
    """Discovers live, through the PROVIDERS dict (adapter name -> (label, discover) tuple; `discover` is an async callable returning list[ModelOption], called with the OpenAIEndpoint for 'openai' and with no argument for the others, which may raise or never finish; a test replaces the entries to fake discovery), the models of each adapter (or of `adapters`);
    'openai' only with an endpoint. A failed or timed-out discovery gives a ProviderOptions
    with no models and an `error`. It stores nothing."""
    ...
MAX_AGE_ENV: Final = "PROVIDER_LISTS_MAX_AGE_SECONDS"
DEFAULT_MAX_AGE_SECONDS: Final = 3600
def lists_max_age_seconds() -> float:
    """The maximum age in seconds of the stored provider lists: the value of the API environment variable MAX_AGE_ENV (PROVIDER_LISTS_MAX_AGE_SECONDS) read at each call, 3600 (1 hour) when it is not set. A value that is
    not a positive number is treated as not set."""
    ...
async def refresh_provider_options(adapters: Iterable[Adapter] | None=None, *, endpoint: OpenAIEndpoint | None=None) -> dict[str, ProviderOptions]:
    """Discovers the models of each adapter (or of `adapters`) at once, whatever the age of
    the stored lists, as get_provider_options does ('openai' only with an endpoint).
    Each successful discovery (no error, at least one model) is saved in the database
    together with the current UTC time and returned with `refreshed_at` set to that time.
    A failed discovery (error or timeout) saves nothing: the adapter's previously stored list
    (from the database) is returned with its models and its old `refreshed_at`,
    and the failure's message as `error`. With no stored list the adapter is returned with no
    models, the error and `refreshed_at` None. Never raises for a provider's failure."""
    ...
