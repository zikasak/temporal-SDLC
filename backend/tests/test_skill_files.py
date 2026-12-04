"""Agent Skills on disk (app.skills.files): which local skills a checkout offers, how a
local skill hides a global one, what the skill tools return and refuse, and how the
repository's AGENTS.md is limited (FR-283, FR-285, FR-286, FR-287, FR-289, FR-293, NFR-17)."""
import json
from pathlib import Path

import pytest

from app.skills import files
from app.skills.files import Skill, SkillError


def _skill(folder: Path, name: str = 'deploy', description: str = 'Deploy the service',
           body: str = 'Run the deploy steps.') -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / 'SKILL.md').write_text(
        f'---\nname: {name}\ndescription: {description}\n---\n{body}\n')
    return folder


@pytest.mark.parametrize('text, problem', [
    ('name: x\ndescription: y\n', 'must start with a YAML frontmatter'),
    ('---\nname: x\ndescription: y\n', 'not closed'),
    ('---\nname: [x\n---\n', 'not valid YAML'),
    ('---\n- x\n---\n', 'must be a mapping'),
    ('---\ndescription: y\n---\n', 'lacks a name'),
    ('---\nname: a/b\ndescription: y\n---\n', 'lacks a name'),
    ('---\nname: ".."\ndescription: y\n---\n', 'lacks a name'),
    ('---\nname: 12\ndescription: y\n---\n', 'lacks a name'),
    ('---\nname: x\n---\n', 'lacks a description'),
    ('---\nname: x\ndescription: "   "\n---\n', 'lacks a description'),
    ('---\nname: x\ndescription: "bell \\a"\n---\n', 'lacks a description'),
])
def test_frontmatter_without_a_valid_name_and_description_is_rejected(text, problem):
    with pytest.raises(SkillError, match=problem):
        files.parse_frontmatter(text)


def test_frontmatter_values_are_whitespace_normalised_and_bounded():
    long = 'd' * (files.MAX_DESCRIPTION_CHARS + 50)
    text = f'\ufeff---\nname: "  My   skill "\ndescription: {long}\n...\nBody\n'
    name, description = files.parse_frontmatter(text)
    assert name == 'My skill'
    assert description == 'd' * files.MAX_DESCRIPTION_CHARS


def test_discover_local_keeps_valid_skills_by_name_and_skips_invalid_ones(tmp_path):
    skills_dir = tmp_path / '.agents' / 'skills'
    _skill(skills_dir / 'b-folder', name='beta', description='Second')
    _skill(skills_dir / 'a-folder', name='alpha', description='First')
    # The same name again in a later folder: the first folder by name wins.
    _skill(skills_dir / 'c-folder', name='alpha', description='Duplicate')
    (skills_dir / 'no-skill-md').mkdir()
    broken = skills_dir / 'broken'
    broken.mkdir()
    (broken / 'SKILL.md').write_text('no frontmatter here')
    (skills_dir / 'stray.md').write_text('---\nname: stray\ndescription: file\n---\n')
    _skill(tmp_path / 'elsewhere', name='linked', description='Outside')
    (skills_dir / 'linked').symlink_to(tmp_path / 'elsewhere', target_is_directory=True)

    found = files.discover_local(tmp_path)

    assert [(skill.name, skill.description, skill.root.name, skill.source)
            for skill in found] == [('alpha', 'First', 'a-folder', 'local'),
                                    ('beta', 'Second', 'b-folder', 'local')]


def test_discover_local_without_a_checkout_or_skills_folder_finds_nothing(tmp_path):
    assert files.discover_local(None) == []
    assert files.discover_local(tmp_path) == []
    (tmp_path / '.agents').mkdir()
    (tmp_path / '.agents' / 'skills').write_text('not a folder')
    assert files.discover_local(tmp_path) == []


def test_a_local_skill_hides_a_global_one_of_the_same_name(tmp_path):
    local = [Skill('deploy', 'local deploy', tmp_path / 'l', 'local')]
    global_skills = [Skill('deploy', 'global deploy', tmp_path / 'g', 'global'),
                     Skill('audit', 'global audit', tmp_path / 'a', 'global')]
    merged = files.merge(local, global_skills)
    assert [(skill.name, skill.source) for skill in merged] == [('audit', 'global'),
                                                               ('deploy', 'local')]


def test_skill_files_lists_regular_files_skill_md_first_and_skips_links_and_tooling(tmp_path):
    root = _skill(tmp_path / 'skill')
    (root / 'a.txt').write_text('a')
    (root / 'scripts').mkdir()
    (root / 'scripts' / 'run.sh').write_text('echo hi')
    (root / 'node_modules').mkdir()
    (root / 'node_modules' / 'dep.js').write_text('x')
    (root / '.git').mkdir()
    (root / '.git' / 'HEAD').write_text('x')
    (tmp_path / 'secret').write_text('outside')
    (root / 'link.txt').symlink_to(tmp_path / 'secret')
    assert files.skill_files(root) == ['SKILL.md', 'a.txt', 'scripts/run.sh']


def test_read_skill_returns_its_instructions_and_names_its_other_files(tmp_path):
    root = _skill(tmp_path / 'skill', body='Follow these steps.')
    (root / 'reference.md').write_text('More')
    skills = [Skill('deploy', 'Deploy', root)]
    text = files.read_text(skills, ' DEPLOY ')
    assert text.startswith('---\nname: deploy\n')
    assert 'Follow these steps.' in text
    assert text.endswith('[Other files of this skill, readable with read_skill_file: '
                         'reference.md]')
    assert files.read_text(skills, 'missing') == (
        "No skill is named 'missing'; call list_skills for the available skills.")


def test_an_exact_name_wins_over_a_case_insensitive_one(tmp_path):
    upper = _skill(tmp_path / 'upper', name='Deploy', body='upper')
    lower = _skill(tmp_path / 'lower', name='deploy', body='lower')
    skills = [Skill('Deploy', 'x', upper), Skill('deploy', 'x', lower)]
    assert 'lower' in files.read_text(skills, 'deploy')
    assert 'upper' in files.read_text(skills, 'Deploy')


@pytest.mark.parametrize('path', ['../secret', '/etc/passwd', 'sub/../../secret',
                                  'C:/secret', '..\\secret', '', 'missing.txt', 'sub',
                                  'escape.txt'])
def test_read_skill_file_refuses_paths_outside_the_skill_and_missing_files(tmp_path, path):
    root = _skill(tmp_path / 'skill')
    (root / 'sub').mkdir()
    (tmp_path / 'secret').write_text('top secret')
    (root / 'escape.txt').symlink_to(tmp_path / 'secret')
    text = files.read_file_text([Skill('deploy', 'x', root)], 'deploy', path)
    assert text == f"The skill 'deploy' has no file {path!r}; read_skill lists its files."


def test_read_skill_file_returns_text_and_refuses_binary_content(tmp_path):
    root = _skill(tmp_path / 'skill')
    (root / 'sub').mkdir()
    (root / 'sub' / 'notes.md').write_text('Notes ✓')
    (root / 'tool.bin').write_bytes(b'\x7fELF\0\0\x01')
    (root / 'latin.txt').write_bytes(b'caf\xe9 au lait')
    skills = [Skill('deploy', 'x', root)]
    assert files.read_file_text(skills, 'deploy', 'sub/notes.md') == 'Notes ✓'
    assert files.read_file_text(skills, 'deploy', 'tool.bin') == (
        'tool.bin is a binary file; only text files of a skill can be read.')
    assert files.read_file_text(skills, 'deploy', 'latin.txt') == (
        'latin.txt is a binary file; only text files of a skill can be read.')
    assert files.read_file_text(skills, 'nope', 'sub/notes.md').startswith(
        "No skill is named 'nope'")


def test_a_long_file_is_cut_at_the_cap_even_through_a_multibyte_character(tmp_path):
    path = tmp_path / 'long.md'
    # The cap falls inside the last 3-byte character.
    path.write_bytes(b'a' * (files.FILE_CAP - 1) + '€'.encode() * 10)
    text = files.file_text(path, 'long.md')
    notice = '\n\n[long.md was truncated: only its first 64 KB are shown.]'
    assert text.endswith(notice)
    # The partial character is dropped rather than the file refused as binary.
    assert text[:-len(notice)] == 'a' * (files.FILE_CAP - 1)


def test_skill_tools_are_offered_only_with_skills_and_answer_through_the_list(tmp_path):
    assert files.build_tools([]) == []
    root = _skill(tmp_path / 'skill', body='Body text')
    tools = {tool.name: tool for tool in files.build_tools([Skill('deploy', 'Deploy it', root)])}
    assert set(tools) == {'list_skills', 'read_skill', 'read_skill_file'}
    assert json.loads(tools['list_skills'].invoke({})) == {
        'skills': [{'name': 'deploy', 'description': 'Deploy it'}]}
    assert 'Body text' in tools['read_skill'].invoke({'name': 'deploy'})
    assert 'Body text' in tools['read_skill_file'].invoke({'name': 'deploy',
                                                           'path': 'SKILL.md'})


def test_agents_md_is_truncated_with_a_notice_only_above_a_positive_limit():
    assert files.limit_agents_md('abcdef', 0) == 'abcdef'
    assert files.limit_agents_md('abcdef', 6) == 'abcdef'
    assert files.limit_agents_md('abcdef', 4) == (
        'abcd\n\n[AGENTS.md was truncated to its first 4 characters of 6; the rest was '
        'left out.]')


def test_only_the_root_agents_md_with_content_is_read(tmp_path):
    assert files.read_agents_md(None, 100) is None
    assert files.read_agents_md(tmp_path, 100) is None
    (tmp_path / 'sub').mkdir()
    (tmp_path / 'sub' / 'AGENTS.md').write_text('nested')
    assert files.read_agents_md(tmp_path, 100) is None
    (tmp_path / 'AGENTS.md').write_text('  \n')
    assert files.read_agents_md(tmp_path, 100) is None
    (tmp_path / 'AGENTS.md').write_text('\ufeffUse tabs.')
    assert files.read_agents_md(tmp_path, 100) == 'Use tabs.'
    assert files.read_agents_md(tmp_path, 3).startswith('Use\n\n[AGENTS.md was truncated')


def test_guidance_names_the_agents_md_and_skill_tools_only_when_present(tmp_path):
    skill = Skill('deploy', 'x', tmp_path)
    assert files.guidance([], None) == ''
    assert files.guidance([skill], None) == files.GUIDANCE
    with_agents = files.guidance([], '\nUse tabs.\n')
    assert with_agents == '\n\nThe repository\'s AGENTS.md, the instructions its ' \
        'maintainers give agents working on it:\n<agents_md>\nUse tabs.\n</agents_md>'
    assert files.guidance([skill], 'Use tabs.').endswith(files.GUIDANCE)


def test_a_snapshot_round_trips_the_skills_and_agents_md_and_replaces_an_earlier_one(tmp_path):
    root = _skill(tmp_path / 'source', body='Snapshot body')
    (root / 'ref').mkdir()
    (root / 'ref' / 'notes.md').write_text('notes')
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    (workspace / files.SNAPSHOT_DIR).mkdir()
    (workspace / files.SNAPSHOT_DIR / 'stale.txt').write_text('old')

    files.write_snapshot(workspace, [Skill('deploy', 'Deploy it', root, 'global')], 'Use tabs.')

    skills, agents_md = files.read_snapshot(workspace)
    assert agents_md == 'Use tabs.'
    assert [(skill.name, skill.description, skill.source) for skill in skills] == [
        ('deploy', 'Deploy it', 'global')]
    assert not (workspace / files.SNAPSHOT_DIR / 'stale.txt').exists()
    assert files.read_file_text(skills, 'deploy', 'ref/notes.md') == 'notes'
    assert 'Snapshot body' in files.read_text(skills, 'deploy')

    files.write_snapshot(workspace, [], None)
    assert not (workspace / files.SNAPSHOT_DIR).exists()
    assert files.read_snapshot(workspace) == ([], None)


def test_a_corrupt_snapshot_index_yields_no_skills(tmp_path):
    target = tmp_path / files.SNAPSHOT_DIR
    target.mkdir()
    (target / files.SNAPSHOT_INDEX).write_text('not json')
    assert files.read_snapshot(tmp_path) == ([], None)
    (target / files.SNAPSHOT_INDEX).write_text(json.dumps(
        {'skills': [{'name': 'x', 'description': 'y', 'dir': '../escape'}, 'junk'],
         'agents_md': ''}))
    assert files.read_snapshot(tmp_path) == ([], None)


def _colon_skill(tmp_path: Path) -> Path:
    root = _skill(tmp_path / 'deploy')
    (root / 'notes:v2.md').write_text('colon')
    (root / 'a:b').mkdir()
    (root / 'a:b' / 'x.md').write_text('nested colon')
    (root / 'ref').mkdir()
    (root / 'ref' / 'notes.md').write_text('notes')
    return root


def test_files_with_a_colon_in_their_path_are_not_listed_and_every_listed_file_reads(tmp_path):
    root = _colon_skill(tmp_path)
    skills = [Skill('deploy', 'Deploy the service', root)]
    assert files.skill_files(root) == ['SKILL.md', 'ref/notes.md']
    text = files.read_text(skills, 'deploy')
    listed = text.rsplit(f'{files.READ_FILE_TOOL}: ', 1)[1].rstrip(']').split(', ')
    assert listed == ['ref/notes.md']
    assert 'notes:v2.md' not in text and 'a:b' not in text
    for path in listed:
        assert files.read_file_text(skills, 'deploy', path) == (root / path).read_text()


def test_the_workspace_copy_holds_exactly_the_listed_files(tmp_path):
    root = _colon_skill(tmp_path)
    workspace = tmp_path / 'workspace'
    files.write_snapshot(workspace, [Skill('deploy', 'Deploy the service', root)], None)
    copy = workspace / files.SNAPSHOT_DIR / '0'
    copied = sorted(path.relative_to(copy).as_posix() for path in copy.rglob('*')
                    if path.is_file())
    assert copied == sorted(files.skill_files(root)) == ['SKILL.md', 'ref/notes.md']
