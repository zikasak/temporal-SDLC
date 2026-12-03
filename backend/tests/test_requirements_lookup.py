"""The requirements a requirement ID in a conversation can be looked up as
(app.requirements.lookup): the recognised forms of an ID and which version of a
requirement wins (FR-119, FR-122, FR-124, FR-265)."""
import pytest

from app.requirements.lookup import canonical_id, lookup_requirements


@pytest.mark.parametrize('value, expected', [
    ('FR-12', 'FR-12'), ('fr12', 'FR-12'), (' nfr-3 ', 'NFR-3'), ('Tr-007', 'TR-007'),
    ('FR--12', None), ('FR 12', None), ('12', None), ('FR-', None), ('FR-1a', None),
    ('', None), (None, None), ('FR-12 and FR-13', None),
])
def test_canonical_id_accepts_any_case_with_or_without_the_dash(value, expected):
    assert canonical_id(value) == expected


def test_a_session_version_replaces_the_existing_one_and_retired_ones_are_marked():
    existing = [{'id': 'FR-1', 'category': 'functional', 'title': 'Old',
                 'description': 'old text', 'priority': 'must', 'component': 'API'},
                {'id': 'FR-2', 'title': 'Kept', 'category': 'functional', 'priority': 'could'}]
    recorded = [{'id': 'fr1', 'category': 'functional', 'title': 'New',
                 'description': 'new text', 'priority': 'should', 'component': None}]
    retired = [{'id': 'FR-2', 'title': 'Kept', 'category': 'functional',
                'priority': 'could'}]
    assert lookup_requirements(recorded, existing, retired) == [
        {'id': 'FR-1', 'category': 'functional', 'title': 'New', 'description': 'new text',
         'priority': 'should', 'component': None, 'retired': False},
        {'id': 'FR-2', 'category': 'functional', 'title': 'Kept', 'description': '',
         'priority': 'could', 'component': None, 'retired': True},
    ]


def test_missing_or_unknown_fields_fall_back_to_what_the_id_tells():
    entries = lookup_requirements([
        {'id': 'NFR-4', 'category': 'bogus', 'priority': 'urgent', 'title': None},
        {'id': 'TR-1'},
        {'id': 'XY-9'},
        {'id': 'not an id'},
        'FR-5',
        None,
    ])
    assert [(e['id'], e['category'], e['priority'], e['title']) for e in entries] == [
        ('NFR-4', 'non_functional', 'must', ''),
        ('TR-1', 'technical', 'must', ''),
        ('XY-9', 'functional', 'must', ''),
    ]


def test_nothing_recorded_looks_up_nothing():
    assert lookup_requirements(None) == []
    assert lookup_requirements([], None, None) == []
