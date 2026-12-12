from typing import Literal
from pydantic import BaseModel
class ModelSettings(BaseModel):
    adapter: Literal['pi', 'openai', 'claude'] = 'openai'
    model: str
    thinking_level: str
    compaction_tokens: int

Adapter = Literal['pi', 'openai', 'claude']

class WorkflowSettings(BaseModel):
    workflows: dict[WorkflowType, ModelSettings]
WorkflowType = Literal['chat', 'requirements', 'requirements_review', 'api_design', 'implementation', 'test_generation', 'diagnosis', 'documentation', 'review', 'routing']

class AgentSettings(BaseModel):
    contract_embed_chars: int
    agents_md_chars: int

def default_model_settings(openai_ready: bool) -> ModelSettings:
    ...
