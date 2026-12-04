"""What a session's user can mention: the files of its repository checkout as the
checked-out commit tracks them, and the skills its model gets; and their contents, for the
web client's read-only viewer.

The API reads the checkout from the disk it shares with the workers, as
app.requirements.lookup does; a checkout that is not on this host is reported as not
checked out."""

import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict

from app.asyncio_utils import run_sync
from app.config import GENERATED_CODE_DIR
from app.github import checkout as repository_checkout
from app.skills import files as skill_files
from app.skills.files import Skill
from app.skills.service import available_skills

logger = logging.getLogger(__name__)

# The most paths one index lists; a larger repository's list is cut and marked truncated.
MAX_INDEX_FILES = 50_000
# The most of a file the viewer is sent; longer files are cut and marked truncated.
VIEW_BYTES = 256 * 1024
# A file holding a NUL byte this early is shown as binary, without its content.
BINARY_PROBE_BYTES = 8 * 1024
# Regular files only: links and submodules are not readable by the interviewer either.
REGULAR_MODES = (b'100644', b'100755')
_CACHE_SIZE = 256

# The sessions with a composer, by their ID's prefix, and the workflow type whose skills
# their model gets (onboarding and architecture turns take the API design stage's).
SESSION_KINDS: dict[str, str] = {
    'requirements-session-': 'requirements',
    'onboarding-session-': 'api_design',
    'architecture-session-': 'api_design',
    'api-design-session-': 'api_design',
    # A chat's session: the ID of its first request.
    'llm-request-': 'chat',
}
SESSION_ID_PATTERN = re.compile(
    '(' + '|'.join(re.escape(prefix) for prefix in SESSION_KINDS) + ')[0-9a-f]{32}')


class UnknownSession(LookupError):
    """Not the ID of a session that mentions can be made in."""


class NotCheckedOut(LookupError):
    """The session has no repository checkout on this host (yet)."""


class NotFound(LookupError):
    """A path outside the index, or a skill the session's model does not get."""


class SkillEntry(TypedDict):
    name: str
    description: str
    # local (the repository's .agents/skills) or global (uploaded by the administrator).
    source: str


class MentionIndex(TypedDict):
    commit: str
    files: list[str]
    truncated: bool
    skills: list[SkillEntry]


class FileView(TypedDict):
    path: str
    commit: str
    # Empty for a binary file, whose content is not sent.
    content: str
    binary: bool
    truncated: bool
    size: int


class SkillView(TypedDict):
    name: str
    description: str
    source: str
    content: str
    files: list[str]


@dataclass(frozen=True)
class _Files:
    paths: tuple[str, ...]
    truncated: bool


_files_cache: dict[tuple[Path, str], _Files] = {}


def workflow_type(session_id: str) -> str:
    """The workflow type whose skills the session's model gets; UnknownSession for an ID
    of no session with a composer."""
    match = SESSION_ID_PATTERN.fullmatch(session_id)
    if not match:
        raise UnknownSession(session_id)
    return SESSION_KINDS[match.group(1)]


def _checkout(session_id: str) -> tuple[Path, str]:
    """The session's checkout and its commit; NotCheckedOut without one on this host."""
    workflow_type(session_id)
    root = repository_checkout.checkout_path(GENERATED_CODE_DIR, session_id)
    commit = repository_checkout.checked_out_commit(GENERATED_CODE_DIR, session_id)
    if not commit or not (root / '.git').is_dir():
        raise NotCheckedOut(session_id)
    return root, commit


async def tracked_files(root: Path) -> _Files:
    """The regular files the checkout's index tracks, sorted, at most MAX_INDEX_FILES."""
    code, output = await repository_checkout._git_bytes(  # noqa: SLF001 - the module's own runner
        'ls-files', '-s', '-z', cwd=root)
    if code:
        raise NotCheckedOut(str(root))
    paths: list[str] = []
    for entry in output.split(b'\0'):
        # <mode> <object> <stage>\t<path>
        meta, tab, raw = entry.partition(b'\t')
        if not tab or meta.split(b' ', 1)[0] not in REGULAR_MODES:
            continue
        try:
            paths.append(raw.decode('utf-8'))
        except UnicodeDecodeError:
            # Not a path the model's tools or a mention could name.
            continue
    paths.sort()
    return _Files(tuple(paths[:MAX_INDEX_FILES]), len(paths) > MAX_INDEX_FILES)


async def _files(root: Path, commit: str) -> _Files:
    """tracked_files, read once per checked-out commit."""
    key = (root, commit)
    cached = _files_cache.get(key)
    if cached is None:
        cached = await tracked_files(root)
        if len(_files_cache) >= _CACHE_SIZE:
            _files_cache.clear()
        _files_cache[key] = cached
    return cached


async def session_skills(session_id: str, root: Path | None) -> list[Skill]:
    """The skills the session's model gets: the checkout's local skills and the global
    ones selected for its workflow type, a local skill hiding a global one."""
    return await available_skills(root, workflow_type(session_id))


async def mention_index(session_id: str) -> MentionIndex:
    root, commit = await run_sync(_checkout, session_id)
    files = await _files(root, commit)
    skills = await session_skills(session_id, root)
    return {
        'commit': commit,
        'files': list(files.paths),
        'truncated': files.truncated,
        'skills': [{'name': skill.name, 'description': skill.description,
                    'source': skill.source} for skill in skills],
    }


def _read(root: Path, path: str) -> tuple[bytes, int]:
    target = (root / path).resolve()
    if not target.is_relative_to(root.resolve()) or not target.is_file():
        raise NotFound(path)
    with target.open('rb') as stream:
        data = stream.read(VIEW_BYTES + 1)
    return data, target.stat().st_size


def _text(data: bytes) -> tuple[str | None, bool]:
    """The text of the file's first VIEW_BYTES and whether it was cut; None when binary."""
    truncated = len(data) > VIEW_BYTES
    data = data[:VIEW_BYTES]
    if b'\0' in data[:BINARY_PROBE_BYTES]:
        return None, truncated
    try:
        return data.decode('utf-8'), truncated
    except UnicodeDecodeError as exc:
        # A cut through the last character is not binary content.
        if truncated and exc.start >= len(data) - 3:
            return data[:exc.start].decode('utf-8'), truncated
        return data.decode('utf-8', 'replace'), truncated


async def read_file(session_id: str, path: str) -> FileView:
    """A file of the session's index, as the checkout holds it; NotFound for any other
    path, such as one leaving the checkout, a link or an untracked file."""
    root, commit = await run_sync(_checkout, session_id)
    files = await _files(root, commit)
    if path not in files.paths:
        raise NotFound(path)
    try:
        data, size = await run_sync(_read, root, path)
    except OSError as exc:
        raise NotFound(path) from exc
    content, truncated = _text(data)
    return {'path': path, 'commit': commit, 'content': content or '', 'binary': content is None,
            'truncated': truncated, 'size': size}


async def read_skill(session_id: str, name: str) -> SkillView:
    """A skill the session's model gets: its SKILL.md and its files."""
    try:
        root: Path | None = (await run_sync(_checkout, session_id))[0]
    except NotCheckedOut:
        # A chat without a repository still gets its global skills.
        root = None
    skills = await session_skills(session_id, root)
    skill = next((item for item in skills if item.name == name), None)
    if skill is None:
        raise NotFound(name)

    def read() -> tuple[str, list[str]]:
        text = skill_files.file_text(skill.root / skill_files.SKILL_FILE,
                                     skill_files.SKILL_FILE)
        return text, skill_files.skill_files(skill.root)

    try:
        content, paths = await run_sync(read)
    except OSError as exc:
        raise NotFound(name) from exc
    return {'name': skill.name, 'description': skill.description, 'source': skill.source,
            'content': content, 'files': paths}
