"""The skills and AGENTS.md available to an agent: the repository's local skills plus the
global skills selected for the agent's workflow type, a local skill hiding a global one of
the same name, read afresh at each agent run or activity."""
import logging
from dataclasses import dataclass, field
from pathlib import Path

from langchain_core.tools import BaseTool

from app.asyncio_utils import run_sync
from app.settings.models import DEFAULT_AGENTS_MD_CHARS
from app.skills import files, storage
from app.skills.files import Skill

logger = logging.getLogger(__name__)


@dataclass
class AgentSkills:
    """What an agent gets: the skill tools and its system message section."""
    skills: list[Skill] = field(default_factory=list)
    agents_md: str | None = None

    @property
    def tools(self) -> list[BaseTool]:
        return files.build_tools(self.skills)

    @property
    def guidance(self) -> str:
        return files.guidance(self.skills, self.agents_md)


async def agents_md_limit() -> int:
    from app.settings.storage import get_agent_settings
    try:
        return (await get_agent_settings()).agents_md_chars
    except Exception as exc:  # noqa: BLE001 - the default keeps the agent running
        logger.warning('Agent settings unavailable; using the default AGENTS.md limit: %s', exc)
        return DEFAULT_AGENTS_MD_CHARS


async def available_skills(checkout: Path | None, workflow_type: str) -> list[Skill]:
    local = await run_sync(files.discover_local, checkout)
    try:
        global_skills = await storage.skills_for(workflow_type)
    except Exception as exc:  # noqa: BLE001 - the local skills are still offered
        logger.warning('Global skills unavailable to the %s agent: %s', workflow_type, exc)
        global_skills = []
    return files.merge(local, global_skills)


async def agent_skills(checkout: Path | None, workflow_type: str) -> AgentSkills:
    """The skills and the size-limited root AGENTS.md of the agent working on `checkout`
    (None without a repository) for `workflow_type`."""
    if checkout is not None and not await run_sync(checkout.is_dir):
        checkout = None
    skills = await available_skills(checkout, workflow_type)
    agents_md = (await run_sync(files.read_agents_md, checkout, await agents_md_limit())
                 if checkout is not None else None)
    return AgentSkills(skills, agents_md)


async def write_snapshot(workspace: Path, checkout: Path | None, workflow_type: str) -> None:
    """Copy the stage's skills and AGENTS.md into an agent container's workspace."""
    found = await agent_skills(checkout, workflow_type)
    await run_sync(files.write_snapshot, workspace, found.skills, found.agents_md)
