"""The eval cases' labels hold: a diagnosis case's mutations fail exactly the tests it
names, against a fixture whose own tests all pass, and a routing case labels every
criterion of its brief. A change to a fixture that breaks a label fails here, not as a
wrong score in an eval run."""
import pytest

from evals import diagnosis, fixtures, routing


def test_the_fixtures_pass_their_own_contract_tests():
    for stage in (diagnosis.STAGE, routing.STAGE):
        fixtures.check_fixture(fixtures.load_cases(stage)[0])


@pytest.mark.parametrize('module', (diagnosis, routing), ids=lambda module: module.STAGE)
def test_every_case_fits_its_label(module, tmp_path):
    fixture, cases = fixtures.load_cases(module.STAGE)
    for case in cases:
        work = tmp_path / case['id']
        work.mkdir()
        module.check(case, fixture, work)
