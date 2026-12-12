from app.settings.models import ModelSettings
from typing import Literal
async def get_workflow_settings(workflow_type: Literal['chat', 'requirements', 'requirements_review', 'api_design', 'implementation', 'test_generation', 'diagnosis', 'documentation', 'review', 'routing']) -> ModelSettings:
    """The saved settings of a workflow role; a test fakes this to choose the adapter 'claude'. The names connect and default_model_settings it uses run as they are."""
    ...

from app.settings.models import AgentSettings
from app.settings.models import WorkflowSettings
async def get_settings() -> WorkflowSettings:
    """The saved settings."""
    ...
async def get_agent_settings() -> AgentSettings:
    """The saved agent settings."""
    ...

from app.db import connect as connect

from app.settings.models import default_model_settings as default_model_settings
from typing import Any
from datetime import datetime
async def save_provider_list(adapter: str, options: dict[str, Any], discovered_at: datetime) -> None:
    """Stores in the database the model list `options` (a ProviderOptions as a dict: label, models, error, hint) of the adapter, replacing its previous list, together with the discovery time `discovered_at` (timezone-aware UTC)."""
    ...
async def get_provider_lists() -> dict[str, dict[str, Any]]:
    """The stored model list of each adapter that has one, by adapter name: a ProviderOptions as a dict (label, models, error, hint) plus `refreshed_at`, the ISO 8601 UTC string of its discovery time. An adapter with no stored list is absent."""
    ...
