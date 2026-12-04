from pathlib import Path
from collections.abc import Sequence
from dataclasses import dataclass
@dataclass(frozen=True)
class Skill:
    """A skill: its name, description, its folder `root` (holding SKILL.md and other files) and its source ('local' or 'global')."""
    name: str
    description: str
    root: Path
    source: str = 'local'
def read_text(skills: Sequence[Skill], name: str) -> str:
    """The SKILL.md text of the named skill followed by a bracketed, comma-separated list of the skill's other files (paths relative to its folder). A file whose relative path contains ':' anywhere (name or any folder above it) is never listed; every listed file can be read with read_file_text."""
    ...
def read_file_text(skills: Sequence[Skill], name: str, path: str) -> str:
    """The text of the file at `path` of the named skill, or a message that the skill has no such file. A path containing ':' anywhere is refused."""
    ...
def write_snapshot(workspace: Path, skills: Sequence[Skill], agents_md: str | None) -> None:
    """Copy the skills into `workspace`/skills-snapshot/<index>/ (index = position in `skills`, with an index.json). Each skill's copy holds exactly the files read_text lists plus SKILL.md, and no file whose relative path contains ':'."""
    ...
def skill_files(root: Path) -> list[str]:
    """Paths of the regular files in a skill's folder, relative to it (posix), SKILL.md first. A file whose relative path contains ':' anywhere is left out."""
    ...
