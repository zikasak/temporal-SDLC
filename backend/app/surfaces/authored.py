"""The files a surface's test author owns: only those inside the surface's `tests_dir`, and
never a runner file (NFR-24).

The author's published output of each surface is kept in the session's workspace
(`SessionWorkspace.surface_tests`); it is laid over the delivery's candidate tree for the
surface's runs and written into the repository at publication.
"""

import re
from functools import lru_cache
from pathlib import Path, PurePosixPath

from app.delivery.workspace import SessionWorkspace
from app.surfaces.descriptor import DESCRIPTOR_PATH, Descriptor, Surface


def runner_files(surface: Surface) -> set[str]:
    """The paths that are the surface's runner, which no test author may change."""
    return {item for item in (surface.runner, surface.run, surface.authoring,
                              surface.list_command, DESCRIPTOR_PATH) if item}


def owns(surface: Surface, relative: Path) -> bool:
    """Whether `relative`, a repository path, is a file the surface's test author owns."""
    path = PurePosixPath(relative.as_posix())
    return (path.is_relative_to(PurePosixPath(surface.tests_dir)) and path.as_posix() != surface.tests_dir
            and path.as_posix() not in runner_files(surface)
            and '.git' not in path.parts)


@lru_cache(maxsize=256)
def _glob_regex(pattern: str) -> re.Pattern[str]:
    out, index = [], 0
    while index < len(pattern):
        if pattern.startswith('**/', index):
            out.append('(?:.*/)?')
            index += 3
        elif pattern.startswith('**', index):
            out.append('.*')
            index += 2
        elif pattern[index] == '*':
            out.append('[^/]*')
            index += 1
        elif pattern[index] == '?':
            out.append('[^/]')
            index += 1
        else:
            out.append(re.escape(pattern[index]))
            index += 1
    return re.compile(''.join(out))


def is_test_file(surface: Surface, relative: Path) -> bool:
    """Whether `relative` is a test file of the surface: a file it owns that its
    `test_glob` matches."""
    return owns(surface, relative) and bool(_glob_regex(surface.test_glob).fullmatch(
        relative.as_posix()))


def copy_owned(source: Path, target: Path, surface: Surface) -> None:
    """Copy the files of the surface's test author from `source` (a repository tree or a
    published output), never a link."""
    from app.agent_workflows.host import copy_regular_files

    if source.is_dir():
        copy_regular_files(source, target, include=lambda relative: owns(surface, relative))


def surface_trees(workspace: SessionWorkspace, descriptor: Descriptor,
                  ) -> list[tuple[Surface, Path]]:
    """Each declared surface with the published output of its test author, for those
    that have one."""
    return [(surface, workspace.surface_tests(surface.name))
            for surface in descriptor.surfaces
            if workspace.surface_tests(surface.name).is_dir()]


def overlay(workspace: SessionWorkspace, descriptor: Descriptor, target: Path) -> None:
    """Lay the published tests of every surface over the tree `target`: the files the
    author left replace those of its tests_dir, and files it removed are removed."""
    from app.github.checkout import replace_files

    for surface, files in surface_trees(workspace, descriptor):
        replace_files(files, target, lambda relative, surface=surface: owns(surface, relative))
