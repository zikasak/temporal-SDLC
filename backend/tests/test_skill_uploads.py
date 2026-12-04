"""Validation of a global skill upload (app.skills.uploads): a .zip of one skill folder or
a single SKILL.md, refused when it is too large, malformed or escapes its folder
(FR-287, FR-292, NFR-16)."""
import io
import stat
import zipfile

import pytest

from app.skills.files import SkillError
from app.skills.uploads import MAX_UPLOAD_BYTES, SkillTooLarge, parse_upload

SKILL_MD = b'---\nname: deploy\ndescription: Deploy the service\n---\nSteps\n'


def _zip(entries: dict[str, bytes], links: tuple[str, ...] = ()) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as archive:
        for name, content in entries.items():
            archive.writestr(name, content)
        for name in links:
            info = zipfile.ZipInfo(name)
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            archive.writestr(info, '../../etc/passwd')
    return buffer.getvalue()


def test_a_single_skill_md_is_accepted():
    for filename in ('SKILL.md', 'notes.MD', None, ''):
        parsed = parse_upload(filename, SKILL_MD)
        assert (parsed.name, parsed.description) == ('deploy', 'Deploy the service')
        assert parsed.files == {'SKILL.md': SKILL_MD}


def test_an_archive_is_read_relative_to_its_skill_folder_without_tool_debris():
    data = _zip({'deploy/SKILL.md': SKILL_MD, 'deploy/scripts/run.sh': b'echo',
                 'deploy/.DS_Store': b'x', '__MACOSX/deploy/._SKILL.md': b'x',
                 'deploy/nested/SKILL.md': b'not the top skill'})
    parsed = parse_upload('deploy.zip', data)
    assert parsed.name == 'deploy'
    assert parsed.files == {'SKILL.md': SKILL_MD, 'scripts/run.sh': b'echo',
                            'nested/SKILL.md': b'not the top skill'}


def test_an_archive_is_recognised_by_its_content_whatever_its_name():
    parsed = parse_upload('upload.bin', _zip({'SKILL.md': SKILL_MD, 'a.txt': b'a'}))
    assert parsed.files == {'SKILL.md': SKILL_MD, 'a.txt': b'a'}


@pytest.mark.parametrize('entries, links, problem', [
    ({'deploy/readme.md': b'x'}, (), 'holds no SKILL.md'),
    ({'a/SKILL.md': SKILL_MD, 'b/SKILL.md': SKILL_MD}, (), 'more than one skill folder'),
    ({'deploy/SKILL.md': SKILL_MD, 'other/file.txt': b'x'}, (), 'outside the skill folder'),
    ({'SKILL.md': SKILL_MD, '../escape.txt': b'x'}, (), 'outside the skill folder'),
    ({'SKILL.md': SKILL_MD, '/abs.txt': b'x'}, (), 'outside the skill folder'),
    ({'SKILL.md': SKILL_MD, 'C:/drive.txt': b'x'}, (), 'outside the skill folder'),
    ({'SKILL.md': SKILL_MD, 'dir\\file.txt': b'x'}, (), 'outside the skill folder'),
    ({'SKILL.md': SKILL_MD}, ('link',), 'symbolic link'),
    ({'SKILL.md': b'no frontmatter'}, (), 'must start with a YAML frontmatter'),
    ({'SKILL.md': b'\xff\xfe---'}, (), 'not readable UTF-8'),
    ({'SKILL.md': SKILL_MD + b'\0'}, (), 'not readable text'),
])
def test_malformed_archives_are_rejected_with_the_reason(entries, links, problem):
    with pytest.raises(SkillError, match=problem):
        parse_upload('skill.zip', _zip(entries, links))


@pytest.mark.parametrize('filename, data, problem', [
    ('skill.md', b'', 'The upload is empty'),
    ('skill.zip', b'PK\x03\x04 not really a zip', 'not a readable .zip'),
    ('skill.tar.gz', SKILL_MD, 'Upload a .zip of the skill folder or a single SKILL.md'),
])
def test_empty_unreadable_and_unsupported_uploads_are_rejected(filename, data, problem):
    with pytest.raises(SkillError, match=problem):
        parse_upload(filename, data)


def test_an_archive_with_too_many_files_is_rejected():
    entries = {'SKILL.md': SKILL_MD, **{f'f{n}.txt': b'' for n in range(500)}}
    with pytest.raises(SkillError, match='too many files or too much data'):
        parse_upload('skill.zip', _zip(entries))


def test_uploads_are_limited_to_5_mb():
    at_limit = SKILL_MD + b' ' * (MAX_UPLOAD_BYTES - len(SKILL_MD))
    assert parse_upload('SKILL.md', at_limit).name == 'deploy'
    with pytest.raises(SkillTooLarge, match='at most 5 MB'):
        parse_upload('SKILL.md', at_limit + b' ')


@pytest.mark.parametrize('entries', [
    {'SKILL.md': SKILL_MD, 'notes:v2.md': b'x'},
    {'SKILL.md': SKILL_MD, 'deploy/notes:v2.md': b'x'},
    {'skill/SKILL.md': SKILL_MD, 'skill/deploy/notes:v2.md': b'x'},
])
def test_an_archive_with_a_colon_anywhere_in_a_path_is_rejected(entries):
    with pytest.raises(SkillError, match='notes:v2.md'):
        parse_upload('skill.zip', _zip(entries))
