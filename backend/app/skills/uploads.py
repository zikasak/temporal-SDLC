"""Validation of a global skill upload: a .zip of the skill folder or a single SKILL.md."""
import io
import stat
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import PurePosixPath

from app.skills.files import MAX_SKILL_FILES, SKILL_FILE, SkillError, parse_frontmatter

# The largest upload accepted (NFR-16).
MAX_UPLOAD_BYTES = 5 * 1024 * 1024
# The most an archive may unpack to, against archives that expand enormously.
MAX_UNPACKED_BYTES = 50 * 1024 * 1024
# Entries an archive tool adds that are no part of the skill.
_IGNORED_PREFIXES = ('__MACOSX/',)
_IGNORED_NAMES = {'.DS_Store', 'Thumbs.db'}


class SkillTooLarge(Exception):
    """An upload larger than MAX_UPLOAD_BYTES."""


@dataclass(frozen=True)
class ParsedSkill:
    name: str
    description: str
    # Path relative to the skill's folder -> content; SKILL.md included.
    files: dict[str, bytes]


def _is_zip(filename: str, data: bytes) -> bool:
    return filename.lower().endswith('.zip') or data[:4] in (b'PK\x03\x04', b'PK\x05\x06')


def _relative(name: str) -> PurePosixPath:
    """An archive entry's path; SkillError when it points outside the archive or holds
    ':' anywhere (such files could never be listed or read by the skill tools)."""
    if '\\' in name or name.startswith('/') or ':' in name.split('/', 1)[0]:
        raise SkillError(f'The archive holds a path outside the skill folder: {name}')
    if ':' in name:
        raise SkillError(f"The archive holds a path with ':', which skill file paths may "
                         f'not contain: {name}')
    path = PurePosixPath(name)
    if '..' in path.parts or path.is_absolute():
        raise SkillError(f'The archive holds a path outside the skill folder: {name}')
    return path


def _archive_entries(data: bytes) -> dict[str, bytes]:
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
        infos = archive.infolist()
    except (zipfile.BadZipFile, zipfile.LargeZipFile, OSError, ValueError) as exc:
        raise SkillError('The upload is not a readable .zip archive.') from exc
    entries: dict[str, bytes] = {}
    total = 0
    with archive:
        for info in infos:
            path = _relative(info.filename)
            if info.is_dir():
                continue
            text = path.as_posix()
            if text.startswith(_IGNORED_PREFIXES) or path.name in _IGNORED_NAMES:
                continue
            if stat.S_ISLNK(info.external_attr >> 16):
                raise SkillError(f'The archive holds a symbolic link, which a skill may not '
                                 f'contain: {text}')
            total += info.file_size
            if total > MAX_UNPACKED_BYTES or len(entries) >= MAX_SKILL_FILES:
                raise SkillError('The archive unpacks to too many files or too much data '
                                 'for a skill.')
            try:
                entries[text] = archive.read(info)
            except (zipfile.BadZipFile, RuntimeError, NotImplementedError, OSError,
                    zlib.error, EOFError) as exc:
                raise SkillError('The upload is not a readable .zip archive.') from exc
    return entries


def _skill_folder(entries: dict[str, bytes]) -> dict[str, bytes]:
    """The archive's files relative to the folder of its SKILL.md."""
    candidates = [PurePosixPath(path) for path in entries if PurePosixPath(path).name == SKILL_FILE]
    if not candidates:
        raise SkillError('The archive holds no SKILL.md.')
    depth = min(len(path.parts) for path in candidates)
    top = [path for path in candidates if len(path.parts) == depth]
    if len(top) > 1:
        raise SkillError('The archive holds more than one skill folder; upload one skill '
                         'at a time.')
    folder = top[0].parent
    files = {}
    for name, content in entries.items():
        path = PurePosixPath(name)
        if folder.parts and path.parts[:len(folder.parts)] != folder.parts:
            raise SkillError(f'The archive holds a path outside the skill folder: {name}')
        files[PurePosixPath(*path.parts[len(folder.parts):]).as_posix()] = content
    return files


def parse_upload(filename: str | None, data: bytes) -> ParsedSkill:
    """The skill an upload holds; SkillTooLarge above 5 MB, SkillError when it does not
    follow the Agent Skills format."""
    if len(data) > MAX_UPLOAD_BYTES:
        raise SkillTooLarge(f'A skill upload may be at most {MAX_UPLOAD_BYTES // (1024 * 1024)} MB.')
    if not data:
        raise SkillError('The upload is empty.')
    name = PurePosixPath((filename or '').replace('\\', '/')).name
    if _is_zip(name, data):
        files = _skill_folder(_archive_entries(data))
    elif not name or name.lower().endswith('.md'):
        files = {SKILL_FILE: data}
    else:
        raise SkillError('Upload a .zip of the skill folder or a single SKILL.md.')
    try:
        text = files[SKILL_FILE].decode('utf-8')
    except UnicodeDecodeError as exc:
        raise SkillError('SKILL.md is not readable UTF-8 text.') from exc
    if '\0' in text:
        raise SkillError('SKILL.md is not readable text.')
    skill_name, description = parse_frontmatter(text)
    return ParsedSkill(skill_name, description, files)
