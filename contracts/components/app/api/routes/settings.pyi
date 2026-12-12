from typing import Any
@router.get('')
async def read_settings(user: dict=...):
    """GET /settings. Answers from the database alone, never discovering a provider's models, so it does not wait for any provider and answers successfully even when every provider's discovery would never finish. The returned dict has the keys workflows, agent, workflow_labels, providers, openai_endpoint (and build_cache for the administrator) as before. `providers` holds, by adapter name, the stored list of each adapter that has one (a ProviderOptions as a dict: label, models, error, hint, refreshed_at, the ISO 8601 UTC string of its discovery time), with the openai adapter only while an OpenAI endpoint is saved; an adapter with no stored list is listed with its label, no models, error null and refreshed_at null. Each provider entry also carries `stale`, a bool computed by the API: true when its list is missing (refreshed_at null) or older than the maximum age (the environment variable PROVIDER_LISTS_MAX_AGE_SECONDS, 3600 seconds when not set), false otherwise. `provider_max_age_seconds` is that maximum age in seconds. The same route with the query `refresh=true` (GET /settings?refresh=true) answers the same dict, but with every provider's list discovered at once whatever its age (stored with its discovery time when the discovery succeeds; on a failure the old stored list with the failure as its `error`); there is no separate providers endpoint. `user` is the signed-in user as a dict with an `id`; the administrator is the user whose id is the first account's. Errors are raised as HTTPException."""
    ...
router: Any

from app.settings.providers import get_provider_options as get_provider_options

from app.api.errors import http_error as http_error
