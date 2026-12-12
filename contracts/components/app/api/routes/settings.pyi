from typing import Any
@router.get('')
async def read_settings(user: dict=...):
    """GET /settings. Answers from the database alone, never discovering a provider's models, so it does not wait for any provider and answers successfully even when every provider's discovery would never finish. The returned dict has the keys workflows, agent, workflow_labels, providers, openai_endpoint (and build_cache for the administrator) as before. `providers` holds, by adapter name, the stored list of each adapter that has one (a ProviderOptions as a dict: label, models, error, hint, refreshed_at, the ISO 8601 UTC string of its discovery time), with the openai adapter only while an OpenAI endpoint is saved; an adapter with no stored list is listed with its label, no models, error null and refreshed_at null. `provider_max_age_seconds` is the maximum age of the stored lists in seconds. `user` is the signed-in user as a dict with an `id`; the administrator is the user whose id is the first account's. Errors are raised as HTTPException."""
    ...
router: Any

from app.settings.providers import get_provider_options as get_provider_options

from app.api.errors import http_error as http_error
