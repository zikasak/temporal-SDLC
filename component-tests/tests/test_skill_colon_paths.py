"""Skill files whose relative path contains ':' are neither listed nor copied.

Seam: app.skills.files (Skill, read_text, read_file_text, skill_files, write_snapshot).
Every function works on a skill folder on the local filesystem, so each test builds the
folder in a tmp dir; nothing of the service is faked.
"""
from __future__ import annotations

from pathlib import Path

from app.skills.files import Skill, read_file_text, read_text, skill_files, write_snapshot

SKILL_NAME = "deploy"

# Files with ':' in their relative path (in the name, or in a folder above it).
COLON_FILES = {
    "notes:v2.md": "colon file content 7f1c\n",
    "a:b/x.md": "colon folder content 92ad\n",
}
# Ordinary files of the skill, each with content no other file has.
PLAIN_FILES = {
    "ref/guide.md": "guide content 3b8e\n",
    "scripts/run.sh": "echo run content 5d0a\n",
    "notes.md": "plain notes content c41f\n",
}
SKILL_MD = (
    "---\n"
    f"name: {SKILL_NAME}\n"
    "description: Deploys the service\n"
    "---\n"
    "Deploy the service carefully.\n"
)


def make_skill(tmp_path: Path) -> Skill:
    root = tmp_path / "skills" / SKILL_NAME
    root.mkdir(parents=True)
    (root / "SKILL.md").write_text(SKILL_MD)
    for rel, text in {**COLON_FILES, **PLAIN_FILES}.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return Skill(name=SKILL_NAME, description="Deploys the service", root=root)


def listed_files(text: str) -> set[str]:
    """The test skill's known other files whose path appears in the read_text output.

    Independent of the wording or layout around the list: each known path (plain or
    with ':') counts as listed when it appears in the text.
    """
    return {rel for rel in (*PLAIN_FILES, *COLON_FILES) if rel in text}


class TestColonPathsInSkillFiles:
    def test_every_listed_file_is_readable_and_colon_paths_are_not_listed(
            self, tmp_path: Path) -> None:
        # requirement: FR-295, TR-19
        skill = make_skill(tmp_path)

        output = read_text([skill], SKILL_NAME)
        listed = listed_files(output)

        assert not [p for p in listed if ":" in p], (
            f"read_text lists files with ':' in their path: {sorted(listed)}")
        assert "a:b" not in output, f"read_text lists the folder 'a:b': {output!r}"
        assert listed == set(PLAIN_FILES), (
            f"read_text should list {sorted(PLAIN_FILES)}, listed {sorted(listed)}")
        for rel in sorted(listed):
            text = read_file_text([skill], SKILL_NAME, rel)
            assert PLAIN_FILES[rel].strip() in text, (
                f"listed file {rel!r} is not readable with read_file_text: {text!r}")

        files = skill_files(skill.root)
        assert files and files[0] == "SKILL.md", f"skill_files should start with SKILL.md: {files}"
        assert set(files) == {"SKILL.md", *PLAIN_FILES}, (
            f"skill_files should leave out paths with ':', gave {files}")

    def test_workspace_copy_holds_exactly_the_listed_files(self, tmp_path: Path) -> None:
        # requirement: FR-296, TR-19
        skill = make_skill(tmp_path)
        workspace = tmp_path / "workspace"
        workspace.mkdir()

        listed = listed_files(read_text([skill], SKILL_NAME))
        write_snapshot(workspace, [skill], None)

        copy = workspace / "skills-snapshot" / "0"
        assert copy.is_dir(), f"write_snapshot wrote no copy of the skill at {copy}"
        copied = {p.relative_to(copy).as_posix() for p in copy.rglob("*") if p.is_file()}

        assert copied == {"SKILL.md", *listed}, (
            f"workspace copy {sorted(copied)} differs from the listed files "
            f"{sorted({'SKILL.md', *listed})}")
        assert copied == {"SKILL.md", *PLAIN_FILES}, (
            f"workspace copy should hold SKILL.md and {sorted(PLAIN_FILES)}, "
            f"holds {sorted(copied)}")
        for rel, text in PLAIN_FILES.items():
            assert (copy / rel).read_text() == text, f"copied {rel} differs from the original"
