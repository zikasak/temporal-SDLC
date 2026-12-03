"""The record of files earlier review rounds judged clean (app.review.settled), at the
edges the review rounds in test_deterministic_checks.py do not reach: an unreadable
record, the parts of one round, a run resumed after a pause, and the record's bound."""
import json

from app.review import settled

KEY = 'judgement-key'
DIFFS = {'app/a.py': '+A = 1\n', 'app/b.py': '+B = 1\n'}


def _run(artifact_dir, part, round_id, findings=(), diffs=DIFFS, key=KEY):
    settled.write_pending(artifact_dir, part, round_id, key, diffs)
    settled.record_run(artifact_dir, part, findings)


def test_a_missing_corrupt_or_oversized_record_settles_nothing(tmp_path):
    assert settled.read_record(tmp_path) == []
    record = tmp_path / settled.RECORD
    for text in ('not json', '[]', '{"runs": {"a": 1}}'):
        record.write_text(text)
        assert settled.read_record(tmp_path) == []
    record.write_text(json.dumps({'runs': ['junk', {'round': 'r1', 'files': {}}]}))
    assert settled.read_record(tmp_path) == [{'round': 'r1', 'files': {}}]
    record.write_text(json.dumps({'runs': [{'round': 'r1', 'files': {}}]})
                      + ' ' * settled.MAX_RECORD_BYTES)
    assert settled.read_record(tmp_path) == []


def test_only_clean_unchanged_files_of_another_round_with_the_same_key_are_settled(tmp_path):
    _run(tmp_path, 0, 'r1', findings=[{'path': 'app/b.py'}])
    runs = settled.read_record(tmp_path)
    assert settled.settled_files(runs, DIFFS, KEY, 'r2') == {'app/a.py'}
    # The parts of the round that recorded the run all see the same, unsettled, files.
    assert settled.settled_files(runs, DIFFS, KEY, 'r1') == set()
    # Another judgement key or another diff reviews the file again.
    assert settled.settled_files(runs, DIFFS, 'other-key', 'r2') == set()
    assert settled.settled_files(runs, {'app/a.py': '+A = 2\n'}, KEY, 'r2') == set()


def test_the_latest_run_covering_a_file_decides(tmp_path):
    _run(tmp_path, 0, 'r1')
    _run(tmp_path, 0, 'r2', findings=[{'path': 'app/a.py'}], diffs={'app/a.py': DIFFS['app/a.py']})
    runs = settled.read_record(tmp_path)
    assert settled.settled_files(runs, DIFFS, KEY, 'r3') == {'app/b.py'}


def test_a_finding_without_a_path_unsettles_every_file_of_its_run(tmp_path):
    _run(tmp_path, 0, 'r1', findings=[{'path': ''}])
    assert settled.settled_files(settled.read_record(tmp_path), DIFFS, KEY, 'r2') == set()


def test_a_resumed_run_is_recorded_from_its_pending_note_once(tmp_path):
    settled.write_pending(tmp_path, 1, 'r1', KEY, DIFFS)
    # The worker restarts here; the note survives and the resumed run records it.
    settled.record_run(tmp_path, 1, [])
    assert not (tmp_path / settled.PENDING.format(part=2)).exists()
    # Without a note, recording again adds nothing.
    settled.record_run(tmp_path, 1, [])
    runs = settled.read_record(tmp_path)
    assert len(runs) == 1
    assert settled.settled_files(runs, DIFFS, KEY, 'r2') == {'app/a.py', 'app/b.py'}


def test_the_record_keeps_only_the_latest_runs(tmp_path):
    for number in range(settled.KEPT_RUNS + 5):
        _run(tmp_path, 0, f'r{number}')
    runs = settled.read_record(tmp_path)
    assert len(runs) == settled.KEPT_RUNS
    assert runs[0]['round'] == 'r5' and runs[-1]['round'] == f'r{settled.KEPT_RUNS + 4}'
