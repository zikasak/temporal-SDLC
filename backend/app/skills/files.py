"""Agent Skills on disk, the skill tools and the repository's AGENTS.md.

Copied into the agent images (app/agent_workflows/Dockerfile): only the standard library,
PyYAML and LangChain. A skill follows the Agent Skills standard: a folder holding a
SKILL.md whose YAML frontmatter gives its name and description, plus optional files. The
platform never executes anything a skill bundles or references: its files are only ever
returned to the agent as text."""
import json
import os
import shutil
from collections.abc import Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path, PurePosixPath
from typing import Any

import yaml
from langchain_core.tools import BaseTool, StructuredTool

from app.asyncio_utils import run_sync

SKILL_FILE = 'SKILL.md'
# Local skills: .agents/skills/<name>/SKILL.md at the repository's root.
LOCAL_SKILLS_DIR = PurePosixPath('.agents/skills')
AGENTS_FILE = 'AGENTS.md'
# The most of one skill file returned to the agent; longer text is cut with a notice.
FILE_CAP = 64 * 1024
# The most files of one skill listed or copied into an agent's workspace.
MAX_SKILL_FILES = 500
# Longest name and description taken from a SKILL.md frontmatter.
MAX_NAME_CHARS = 200
MAX_DESCRIPTION_CHARS = 4000
# Where the sandbox worker writes the stage's skills and AGENTS.md into the agent's
# workspace, beside (never inside) the project the agent's work is published from.
SNAPSHOT_DIR = 'skills-snapshot'
SNAPSHOT_INDEX = 'index.json'
SKIPPED_DIRS = {'.git', '__pycache__', 'node_modules'}

LIST_TOOL = 'list_skills'
READ_TOOL = 'read_skill'
READ_FILE_TOOL = 'read_skill_file'
LIST_DESCRIPTION = """List the skills available to you: each skill's name and description.
A skill holds reusable instructions for a kind of work in this project."""
READ_DESCRIPTION = """Return the instructions (SKILL.md) of the skill named `name`, as
list_skills names it, followed by the paths of the skill's other files."""
READ_FILE_DESCRIPTION = """Return, as text, the file at `path` (relative to the skill's
folder, as read_skill lists it) of the skill named `name`. Files are only ever returned as
text, never run."""
GUIDANCE = """

Skills: reusable instructions for kinds of work in this project (Agent Skills) are
available to you through three tools. Call list_skills to see each skill's name and
description. When a skill's description fits the work at hand, read its instructions with
read_skill before you start that work and follow them; read a further file of the skill
that its instructions refer to with read_skill_file. A skill's files are only ever
returned to you as text: the platform never runs a skill's scripts or programs, so do not
expect it to, and use your own tools to do what a skill describes."""
AGENTS_GUIDANCE = """

The repository's AGENTS.md, the instructions its maintainers give agents working on it:
<agents_md>
{content}
</agents_md>"""
TRUNCATION_NOTICE = ('\n\n[AGENTS.md was truncated to its first {limit} characters of '
                     '{total}; the rest was left out.]')


class SkillError(ValueError):
    """A skill that does not follow the Agent Skills format."""


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    # The skill's folder.
    root: Path
    # local (the repository's .agents/skills) or global (uploaded through the web client).
    source: str = 'local'


def _clean(value: Any, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    text = ' '.join(value.split())
    if not text or any(ord(char) < 32 or ord(char) == 127 for char in text):
        return None
    return text[:limit]


def parse_frontmatter(text: str) -> tuple[str, str]:
    """The name and description of a SKILL.md's YAML frontmatter; SkillError when it has
    no frontmatter or lacks either."""
    lines = text.lstrip('﻿').splitlines()
    if not lines or lines[0].strip() != '---':
        raise SkillError('SKILL.md must start with a YAML frontmatter between --- lines '
                         'giving the skill\'s name and description.')
    end = next((index for index, line in enumerate(lines[1:], 1)
                if line.strip() in ('---', '...')), None)
    if end is None:
        raise SkillError('The frontmatter of SKILL.md is not closed with a --- line.')
    try:
        data = yaml.safe_load('\n'.join(lines[1:end]))
    except yaml.YAMLError as exc:
        raise SkillError('The frontmatter of SKILL.md is not valid YAML.') from exc
    if not isinstance(data, dict):
        raise SkillError('The frontmatter of SKILL.md must be a mapping with a name and '
                         'a description.')
    name = _clean(data.get('name'), MAX_NAME_CHARS)
    if name is None or '/' in name or '\\' in name or name in ('.', '..'):
        raise SkillError('The frontmatter of SKILL.md lacks a name.')
    description = _clean(data.get('description'), MAX_DESCRIPTION_CHARS)
    if description is None:
        raise SkillError('The frontmatter of SKILL.md lacks a description.')
    return name, description


def read_skill_folder(folder: Path, source: str = 'local') -> Skill | None:
    """The skill in `folder`, or None when it has no valid SKILL.md."""
    skill_file = folder / SKILL_FILE
    try:
        if folder.is_symlink() or skill_file.is_symlink() or not skill_file.is_file():
            return None
        with skill_file.open('rb') as stream:
            data = stream.read(FILE_CAP + 1)
        name, description = parse_frontmatter(data.decode('utf-8', 'replace'))
    except (OSError, SkillError):
        return None
    return Skill(name, description, folder, source)


def discover_local(checkout: Path | None) -> list[Skill]:
    """The valid local skills of the repository checked out at `checkout`, by name; a
    folder without a SKILL.md, or one without a name or description, is left out."""
    if checkout is None:
        return []
    directory = checkout / LOCAL_SKILLS_DIR
    try:
        if not directory.is_dir() or directory.is_symlink():
            return []
        folders = sorted(item for item in directory.iterdir() if item.is_dir())
    except OSError:
        return []
    found: dict[str, Skill] = {}
    for folder in folders:
        skill = read_skill_folder(folder, 'local')
        if skill is not None and skill.name not in found:
            found[skill.name] = skill
    return [found[name] for name in sorted(found)]


def merge(local: Sequence[Skill], global_skills: Sequence[Skill]) -> list[Skill]:
    """The skills available to a stage: the local ones plus the global ones, a local skill
    hiding a global one of the same name; ordered by name."""
    available = {skill.name: skill for skill in global_skills}
    available.update({skill.name: skill for skill in local})
    return [available[name] for name in sorted(available)]


def skill_files(root: Path) -> list[str]:
    """Paths of the regular files in a skill's folder, relative to it, SKILL.md first. A
    file whose relative path contains ':' anywhere (in its name or any folder above it),
    or that read_skill_file could not read back by its path, is left out."""
    found: list[str] = []
    try:
        for current, directories, files in os.walk(root):
            directories[:] = sorted(name for name in directories if name not in SKIPPED_DIRS
                                    and ':' not in name
                                    and not (Path(current) / name).is_symlink())
            for name in sorted(files):
                if ':' in name:
                    continue
                path = Path(current) / name
                if path.is_symlink() or not path.is_file():
                    continue
                relative = path.relative_to(root).as_posix()
                if ':' in relative or _inside(root, relative) != path:
                    continue
                found.append(relative)
                if len(found) >= MAX_SKILL_FILES:
                    break
            if len(found) >= MAX_SKILL_FILES:
                break
    except OSError:
        return found
    return sorted(found, key=lambda item: (item != SKILL_FILE, item))


def _inside(root: Path, relative: str) -> Path | None:
    """The file at `relative` in `root`, or None when it would leave the folder."""
    relative = relative.strip().replace('\\', '/')
    parts = PurePosixPath(relative).parts
    if not relative or relative.startswith('/') or '..' in parts or ':' in relative:
        return None
    path = root.joinpath(*parts)
    try:
        resolved, base = path.resolve(), root.resolve()
    except OSError:
        return None
    if resolved != base and base not in resolved.parents:
        return None
    return path


def file_text(path: Path, label: str) -> str:
    """The text of a skill file for the agent: refused when binary, cut at FILE_CAP."""
    with path.open('rb') as stream:
        data = stream.read(FILE_CAP + 1)
    truncated = len(data) > FILE_CAP
    data = data[:FILE_CAP]
    if b'\0' in data:
        return f'{label} is a binary file; only text files of a skill can be read.'
    try:
        text = data.decode('utf-8')
    except UnicodeDecodeError as exc:
        # A cut through the last character is not binary content.
        if not truncated or exc.start < len(data) - 3:
            return f'{label} is a binary file; only text files of a skill can be read.'
        text = data[:exc.start].decode('utf-8', 'replace')
    if truncated:
        text += (f'\n\n[{label} was truncated: only its first {FILE_CAP // 1024} KB are '
                 'shown.]')
    return text


def _find(skills: Sequence[Skill], name: str) -> Skill | None:
    wanted = (name or '').strip()
    return next((skill for skill in skills if skill.name == wanted), None) or next(
        (skill for skill in skills if skill.name.casefold() == wanted.casefold()), None)


def list_text(skills: Sequence[Skill]) -> str:
    return json.dumps({'skills': [{'name': skill.name, 'description': skill.description}
                                  for skill in skills]}, ensure_ascii=False)


def read_text(skills: Sequence[Skill], name: str) -> str:
    skill = _find(skills, name)
    if skill is None:
        return f'No skill is named {name!r}; call {LIST_TOOL} for the available skills.'
    try:
        text = file_text(skill.root / SKILL_FILE, SKILL_FILE)
    except OSError:
        return f'The instructions of the skill {skill.name!r} cannot be read.'
    others = [path for path in skill_files(skill.root) if path != SKILL_FILE]
    if others:
        text += ('\n\n[Other files of this skill, readable with '
                 f'{READ_FILE_TOOL}: ' + ', '.join(others) + ']')
    return text


def read_file_text(skills: Sequence[Skill], name: str, path: str) -> str:
    skill = _find(skills, name)
    if skill is None:
        return f'No skill is named {name!r}; call {LIST_TOOL} for the available skills.'
    target = _inside(skill.root, path or '')
    try:
        if target is None or target.is_symlink() or not target.is_file():
            return (f'The skill {skill.name!r} has no file {path!r}; {READ_TOOL} lists '
                    'its files.')
        return file_text(target, path.strip())
    except OSError:
        return f'The file {path!r} of the skill {skill.name!r} cannot be read.'


def build_tools(skills: Sequence[Skill]) -> list[BaseTool]:
    """The skill tools over `skills`; none when no skill is available."""
    if not skills:
        return []
    available = list(skills)

    def list_skills() -> str:
        return list_text(available)

    def read_skill(name: str) -> str:
        return read_text(available, name)

    def read_skill_file(name: str, path: str) -> str:
        return read_file_text(available, name, path)

    tools = []
    for function, name, description in (
            (list_skills, LIST_TOOL, LIST_DESCRIPTION),
            (read_skill, READ_TOOL, READ_DESCRIPTION),
            (read_skill_file, READ_FILE_TOOL, READ_FILE_DESCRIPTION)):
        item = StructuredTool.from_function(function, name=name, description=description)
        item.coroutine = partial(run_sync, function)
        tools.append(item)
    return tools


def limit_agents_md(text: str, limit: int) -> str:
    """AGENTS.md whole when `limit` is 0 or not exceeded, else cut to it with a notice."""
    if limit <= 0 or len(text) <= limit:
        return text
    return text[:limit] + TRUNCATION_NOTICE.format(limit=limit, total=len(text))


def read_agents_md(checkout: Path | None, limit: int) -> str | None:
    """The root AGENTS.md of the checkout (never one in a subfolder), size-limited; None
    without one."""
    if checkout is None:
        return None
    path = checkout / AGENTS_FILE
    try:
        if path.is_symlink() or not path.is_file():
            return None
        text = path.read_bytes().decode('utf-8', 'replace').lstrip('﻿')
    except OSError:
        return None
    if not text.strip():
        return None
    return limit_agents_md(text, limit)


def guidance(skills: Sequence[Skill], agents_md: str | None) -> str:
    """The system message section for the AGENTS.md and the skill tools; empty without
    either."""
    text = AGENTS_GUIDANCE.format(content=agents_md.strip('\n')) if agents_md else ''
    return text + (GUIDANCE if skills else '')


def write_snapshot(workspace: Path, skills: Sequence[Skill], agents_md: str | None) -> None:
    """Copy the skills and the size-limited AGENTS.md into an agent's workspace, where the
    container's skill tools and system message read them; any earlier copy is replaced."""
    target = workspace / SNAPSHOT_DIR
    shutil.rmtree(target, ignore_errors=True)
    if not skills and not agents_md:
        return
    target.mkdir(parents=True)
    index = []
    for number, skill in enumerate(skills):
        folder = target / str(number)
        folder.mkdir()
        for relative in skill_files(skill.root):
            source = _inside(skill.root, relative)
            if source is None:
                continue
            destination = folder.joinpath(*PurePosixPath(relative).parts)
            destination.parent.mkdir(parents=True, exist_ok=True)
            try:
                with source.open('rb') as stream:
                    # What the tools return at most, and enough to tell it was cut.
                    destination.write_bytes(stream.read(FILE_CAP + 1))
            except OSError:
                continue
        index.append({'name': skill.name, 'description': skill.description,
                      'dir': str(number), 'source': skill.source})
    (target / SNAPSHOT_INDEX).write_text(json.dumps(
        {'skills': index, 'agents_md': agents_md}, ensure_ascii=False))


def read_snapshot(workspace: Path) -> tuple[list[Skill], str | None]:
    """The skills and the AGENTS.md the sandbox worker copied into the workspace."""
    target = workspace / SNAPSHOT_DIR
    try:
        data = json.loads((target / SNAPSHOT_INDEX).read_text())
    except (OSError, ValueError):
        return [], None
    if not isinstance(data, dict):
        return [], None
    skills = []
    for item in data.get('skills') or []:
        if not isinstance(item, dict) or not str(item.get('dir', '')).isdigit():
            continue
        skills.append(Skill(str(item.get('name')), str(item.get('description')),
                            target / str(item['dir']), str(item.get('source') or 'local')))
    agents_md = data.get('agents_md')
    return skills, agents_md if isinstance(agents_md, str) and agents_md else None
