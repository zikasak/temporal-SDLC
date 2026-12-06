"""What an author is given of text written from both sides: never the other side's sources.

The implementation's author never sees a test, and a test's author never sees the code.
Their workspaces hold only their own files, but some of the text in their `repair` entry
is written from files of every side: the instructions of a merge fix round carry a
`git diff` of the conflicting files, and the output of a failed test run or of the CI
quotes the source lines its tracebacks went through.

`for_author` keeps, of every diff in that text, the files the author owns
(StageSpec.owns) and leaves out the others with a note naming them, and drops every
source line a traceback or code frame quotes, from any file. What failed, where, and
with what message stays."""

import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

# A diff of one file, as `git diff` begins it; quoted when the path needs it.
_DIFF_HEADER = re.compile(r'^diff --git (?:"a/(.+)" "b/(.+)"|a/(\S+) b/(\S+))$')
# The lines a diff of one file goes on with after its header.
_DIFF_LINE = re.compile(
    r'^(?:[ +-]|@@ |\\ No newline|index |--- |\+\+\+ |new file mode |deleted file mode |'
    r'old mode |new mode |similarity index |dissimilarity index |rename from |rename to |'
    r'copy from |copy to |Binary files )')
# What a run's output says a section of one failure begins and ends with.
_PYTEST_FAILURE = re.compile(r'^_{3,} .+ _{3,}$')
_PYTEST_SECTION = re.compile(r'^(?:={3,}|-{3,}).*$')
# A source line pytest's report of a failure quotes: indented, marked `>` where it failed.
_PYTEST_SOURCE = re.compile(r'^(?:>|    |\t)')
# A Python traceback's frame, whose more indented lines quote the source.
_PYTHON_FRAME = re.compile(r'^(\s*)File "[^"]+", line \d+')
# A code frame of Jest, Vitest, Babel or TypeScript: `  > 12 | source`, `     | ^`.
_CODE_FRAME = re.compile(r'^\s*>?\s*\d+\s*\|(?:\s|$)|^\s*\|\s*[\^~]')
# The output of the service itself, whose source is the implementation's own.
_UNTOUCHED_KEYS = frozenset({'service_log'})


def for_author(context: dict[str, Any], owns: Callable[[Path], bool]) -> dict[str, Any]:
    """The stage context with the text of its `repair` entry fit for the author that owns
    the repository paths `owns` selects."""
    repair = context.get('repair')
    if repair is None:
        return context
    return {**context, 'repair': _clean(repair, owns)}


def _clean(value: Any, owns: Callable[[Path], bool]) -> Any:
    if isinstance(value, str):
        return own_text(value, owns)
    if isinstance(value, list):
        return [_clean(item, owns) for item in value]
    if isinstance(value, dict):
        return {key: item if key in _UNTOUCHED_KEYS else _clean(item, owns)
                for key, item in value.items()}
    return value


def own_text(text: str, owns: Callable[[Path], bool]) -> str:
    """`text` with the diffs of files `owns` does not select left out, and with no source
    line quoted outside a diff."""
    lines = text.split('\n')
    kept: list[str] = []
    prose: list[str] = []
    index = 0
    while index < len(lines):
        header = _DIFF_HEADER.match(lines[index])
        if not header:
            prose.append(lines[index])
            index += 1
            continue
        end = index + 1
        while end < len(lines) and _DIFF_LINE.match(lines[end]):
            end += 1
        kept.extend(without_quoted_source(prose))
        prose = []
        old, new = (header.group(1), header.group(2)) if header.group(1) else (
            header.group(3), header.group(4))
        if _owned(old, owns) and _owned(new, owns):
            kept.extend(lines[index:end])
        else:
            kept.append(f'(The changes to {new} are left out: it is not yours to see.)')
        index = end
    kept.extend(without_quoted_source(prose))
    return '\n'.join(kept)


def _owned(path: str, owns: Callable[[Path], bool]) -> bool:
    relative = Path(path)
    return (not relative.is_absolute() and '..' not in relative.parts
            and bool(relative.parts) and owns(relative))


def without_quoted_source(lines: list[str]) -> list[str]:
    """The lines of a run's output without the source lines its tracebacks and code
    frames quote."""
    kept: list[str] = []
    in_failure = False
    frame_indent: int | None = None
    for line in lines:
        if frame_indent is not None:
            indent = len(line) - len(line.lstrip())
            if line.strip() and indent > frame_indent:
                continue
            frame_indent = None
        if _PYTEST_FAILURE.match(line):
            in_failure = True
            kept.append(line)
            continue
        if _PYTEST_SECTION.match(line):
            in_failure = False
            kept.append(line)
            continue
        frame = _PYTHON_FRAME.match(line)
        if frame:
            frame_indent = len(frame.group(1))
            kept.append(line)
            continue
        if _CODE_FRAME.match(line):
            continue
        if in_failure and _PYTEST_SOURCE.match(line):
            # pytest's report of a failure quotes the source of every frame between its
            # errors (`E`) and locations (`path:line:`).
            continue
        kept.append(line)
    return kept
