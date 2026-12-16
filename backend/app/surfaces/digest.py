"""The digest of a surface's runner code and the diff of it against an approved version.

The digest covers the surface's descriptor entry, its runner Dockerfile,
its run script, its authoring guide, every file of the runner's directory and every regular
file they name explicitly, wherever it is in the repository (the build context is the whole
repository), in a fixed order, so any change of any of them gives another
digest and the administrator's approval of the earlier one no longer applies (FR-338,
FR-339). Never the surface's tests or the application: `.` or a build context does not pull
the repository in, so ordinary deliveries leave the digest unchanged. Each surface has its
own: a change to one never revokes another.
"""

import difflib
import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

from app.surfaces.descriptor import DESCRIPTOR_PATH, Descriptor, Surface

MAX_FILES = 300
# Files of referenced directories beyond MAX_FILES are covered by one hash of their paths and
# contents, so a change to any of them changes the digest; past this many, by one running hash
# of their paths, sizes and contents.
MAX_HASHED_FILES = 20_000
MAX_FILE_BYTES = 512 * 1024
MAX_DEPTH = 6
# Directories that are never part of a runner: version control and dependency or build
# output a runner's build recreates.
SKIPPED_DIRS = frozenset({'.git', 'node_modules', '__pycache__', '.venv', 'venv', 'target',
                          'dist', 'build'})
MAX_DIFF_CHARS = 200_000
# A word of a script that may name a file of the repository.
_WORD = re.compile(r'[A-Za-z0-9_@%+=,./-]+')


@dataclass(frozen=True)
class RunnerFiles:
    """What a surface's runner consists of: its files' text by repository path."""
    files: dict[str, str]
    digest: str


def _inside(root: Path, path: Path) -> Path | None:
    """The file `path` of the repository, when it is a regular file inside `root` and not
    a link out of it."""
    try:
        resolved = path.resolve(strict=True)
        resolved.relative_to(root.resolve())
    except (OSError, ValueError, RuntimeError):
        return None
    return resolved if resolved.is_file() and path.is_file() else None


def _relative(root: Path, path: Path) -> str:
    return path.resolve().relative_to(root.resolve()).as_posix()


def _read(path: Path) -> str | None:
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            return None
        data = path.read_bytes()
    except OSError:
        return None
    if b'\x00' in data:
        # A binary file is covered by its hash alone.
        return None
    return data.decode('utf-8', 'replace')


def _file_hash(path: Path) -> str:
    hasher = hashlib.sha256()
    try:
        with path.open('rb') as handle:
            while chunk := handle.read(1024 * 1024):
                hasher.update(chunk)
    except OSError:
        return 'unreadable'
    return hasher.hexdigest()


def _inside_directory(root: Path, path: Path) -> Path | None:
    """The directory `path` of the repository, when it is one inside `root` and not a link
    out of it."""
    try:
        resolved = path.resolve(strict=True)
        resolved.relative_to(root.resolve())
    except (OSError, ValueError, RuntimeError):
        return None
    return resolved if resolved.is_dir() and path.is_dir() else None


def _under(relative: str, directory: str) -> bool:
    """Whether the repository path `relative` is `directory` or inside it."""
    directory = directory.strip('/')
    return bool(directory) and (relative == directory or relative.startswith(directory + '/'))


class _Scope:
    """What of the repository may be part of a surface's runner: the runner's own files,
    never the surface's tests or the application the tests are about."""

    def __init__(self, surface: Surface) -> None:
        self.runner_dir = surface.runner_dir.strip('/')
        self.tests_dir = surface.tests_dir.strip('/')

    def tests(self, relative: str) -> bool:
        return _under(relative, self.tests_dir)

    def allows(self, relative: str, is_dir: bool) -> bool:
        """Whether a file or directory a runner file names is a support file of the
        runner: inside the runner's directory, and never the repository's root, its tests
        or a directory that holds them."""
        if not relative or relative == '.' or self.tests(relative):
            return False
        if self.tests_dir and is_dir and _under(self.tests_dir, relative):
            return False
        if self.runner_dir:
            return _under(relative, self.runner_dir)
        # A runner at the root of the repository: its single named files only.
        return not is_dir


def _references(root: Path, owner: str, text: str, scope: _Scope, *,
                anywhere: bool = False) -> list[Path]:
    """The support files of a runner a script or Dockerfile names: any of its words that
    is a relative path to a regular file or a directory, from the script's own directory,
    the runner's directory or the repository's root, that the scope allows. `.` never
    names the repository. With `anywhere`, a regular file outside the tests is allowed."""
    found: list[Path] = []
    directories = [Path(owner).parent, Path(scope.runner_dir), Path('')]
    for word in sorted(set(_WORD.findall(text))):
        word = word.strip(',=')
        if word not in ('.', './'):
            # A sentence's full stop is no part of a path; a leading one (`.sdlc/`) is.
            word = word.rstrip('.,=')
        if not word or word in ('.', './') or word.startswith('/') or '..' in word.split('/'):
            continue
        for base in directories:
            path = root / base / word
            candidate = _inside(root, path)
            is_dir = False
            if candidate is None:
                candidate = _inside_directory(root, path)
                is_dir = True
            if candidate is None:
                continue
            relative = _relative(root, candidate)
            if scope.allows(relative, is_dir) or (
                    anywhere and not is_dir and not scope.tests(relative)):
                found.append(candidate)
                break
    return found


class _Tail:
    """The files of the referenced directories past MAX_HASHED_FILES: none is dropped, each
    is folded into one running hash by path and size (and content, up to MAX_FILE_BYTES), in
    the walk's fixed order, so a change to any of them changes the digest."""

    def __init__(self) -> None:
        self.count = 0
        self._hasher = hashlib.sha256()

    def add(self, root: Path, path: Path) -> None:
        try:
            size = path.stat().st_size
        except OSError:
            size = -1
        content = _file_hash(path) if 0 <= size <= MAX_FILE_BYTES else '-'
        self._hasher.update(f'{_relative(root, path)}\0{size}\0{content}\n'.encode())
        self.count += 1

    def text(self) -> str:
        return (f'{self.count} files past the first {MAX_HASHED_FILES} of the referenced '
                f'directories, by path, size and content hash: sha256:{self._hasher.hexdigest()}\n')


def _members(root: Path, directory: Path, tail: _Tail, scope: _Scope) -> list[Path]:
    """Every regular file under the directory, in a fixed order, links out of the
    repository, the directories no runner is made of and the surface's tests left out.
    The first MAX_HASHED_FILES are returned; the rest go into `tail`, never dropped."""
    members: list[Path] = []
    base = root.resolve()
    for current, names, files in os.walk(directory, followlinks=False):
        names[:] = sorted(
            name for name in names if name not in SKIPPED_DIRS
            and not scope.tests((Path(current) / name).relative_to(base).as_posix()))
        for name in sorted(files):
            member = _inside(root, Path(current) / name)
            if member is None or scope.tests(_relative(root, member)):
                continue
            if len(members) < MAX_HASHED_FILES:
                members.append(member)
            else:
                tail.add(root, member)
    return members


def collect(root: Path, surface: Surface) -> dict[str, str]:
    """The text of every file of the surface's runner in the checkout at `root`, by
    repository path; a binary file's text is its content hash. The descriptor entry is the
    first, as `.sdlc/surfaces.yaml#<name>`."""
    files: dict[str, str] = {
        f'{DESCRIPTOR_PATH}#{surface.name}': json.dumps(surface.entry, sort_keys=True,
                                                        indent=2, default=str) + '\n'}
    scope = _Scope(surface)
    pending: list[tuple[Path, int]] = []
    for path in (surface.runner, surface.run, *([surface.authoring] if surface.authoring else [])):
        candidate = _inside(root, root / path)
        if candidate is not None:
            pending.append((candidate, 0))
        else:
            # A runner file that is missing is part of what is approved too.
            files[path] = '<missing>\n'
    if scope.runner_dir:
        # Every file of the runner's own directory is part of the runner, whether or not a
        # script names it by a path a word scan can read (`"$(dirname "$0")/lib.sh"`).
        directory = _inside_directory(root, root / scope.runner_dir)
        if directory is not None:
            pending.append((directory, 0))
    if surface.list_command:
        # The script the list command runs, when it names one; never the tests.
        pending.extend((item, MAX_DEPTH) for item in _references(
            root, surface.runner, surface.list_command, scope, anywhere=True)
            if item.is_file())
    seen: set[str] = set()
    # What the file bound left out: still covered, by one hash of its files.
    overflow: list[Path] = []
    tail = _Tail()
    while pending:
        path, depth = pending.pop(0)
        relative = _relative(root, path)
        if relative in seen:
            continue
        seen.add(relative)
        if path.is_dir():
            # Every file of a referenced directory is part of the runner; what the files
            # of the references of those do not name is not followed.
            for member in _members(root, path, tail, scope):
                if _relative(root, member) not in seen:
                    pending.append((member, MAX_DEPTH))
            continue
        if len(files) >= MAX_FILES:
            overflow.append(path)
            continue
        text = _read(path)
        if text is None:
            files[relative] = f'sha256:{_file_hash(path)}\n'
            continue
        files[relative] = text
        if depth < MAX_DEPTH:
            pending.extend((item, depth + 1)
                           for item in _references(root, relative, text, scope, anywhere=True))
    if tail.count:
        files[f'{DESCRIPTOR_PATH}#{surface.name}/tail-files'] = tail.text()
    if overflow:
        listing = '\n'.join(f'{_relative(root, path)} sha256:{_file_hash(path)}'
                            for path in sorted(overflow, key=lambda item: _relative(root, item)))
        files[f'{DESCRIPTOR_PATH}#{surface.name}/more-files'] = (
            f'{len(overflow)} more files of the runner, by content hash:\n{listing}\n')
    return files


def digest_of(files: dict[str, str]) -> str:
    """SHA-256 over the files in a fixed order: path and content of each, length-prefixed
    so that no two sets of files give the same bytes."""
    hasher = hashlib.sha256()
    for path in sorted(files):
        for part in (path, files[path]):
            data = part.encode('utf-8', 'replace')
            hasher.update(len(data).to_bytes(8, 'big'))
            hasher.update(data)
    return hasher.hexdigest()


def runner_files(root: Path, surface: Surface) -> RunnerFiles:
    files = collect(root, surface)
    return RunnerFiles(files=files, digest=digest_of(files))


def digests(root: Path, descriptor: Descriptor) -> dict[str, RunnerFiles]:
    """The runner files and digest of each surface the descriptor declares."""
    return {surface.name: runner_files(root, surface) for surface in descriptor.surfaces}


def diff(approved: dict[str, str] | None, current: dict[str, str]) -> str:
    """The unified diff of the runner files against the last approved version: every file
    is added when none was approved. Bounded."""
    approved = approved or {}
    chunks: list[str] = []
    for path in sorted({*approved, *current}):
        before = approved.get(path)
        after = current.get(path)
        if before == after:
            continue
        lines = difflib.unified_diff(
            (before or '').splitlines(keepends=True), (after or '').splitlines(keepends=True),
            fromfile=f'a/{path}' if before is not None else '/dev/null',
            tofile=f'b/{path}' if after is not None else '/dev/null')
        chunks.append(''.join(line if line.endswith('\n') else line + '\n' for line in lines))
    text = ''.join(chunks)
    return text if len(text) <= MAX_DIFF_CHARS else text[:MAX_DIFF_CHARS] + '\n… diff truncated\n'
