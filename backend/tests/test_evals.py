"""The eval cases' labels hold: a diagnosis case's mutations fail exactly the tests it
names, a routing case's probes say of the service what its routes say, and nothing an
agent is given tells the label. And the scores tell a stage that does its job from one
that takes a shortcut. A change that breaks either fails here, not as a wrong score in an
eval run."""
import asyncio
from types import SimpleNamespace

import pytest
from temporalio.exceptions import ApplicationError

from app.docker_agents import AgentCredentialsError
from evals import __main__ as cli
from evals import diagnosis, fixtures, routing, scoring

CASES = [pytest.param(module, case, id=f'{module.STAGE}-{case["id"]}')
         for module in (diagnosis, routing)
         for case in fixtures.load_cases(module.STAGE)[1]]


def test_the_fixtures_pass_their_own_contract_tests():
    for stage in (diagnosis.STAGE, routing.STAGE):
        fixtures.check_fixture(fixtures.load_cases(stage)[0])


@pytest.mark.parametrize('module, case', CASES)
def test_every_case_fits_its_label(module, case, tmp_path):
    module.check(case, fixtures.load_cases(module.STAGE)[0], tmp_path)


def summary(module, answer) -> dict[str, float]:
    """The summary of a stage that gives every case what `answer` says of its item."""
    fixture, cases = fixtures.load_cases(module.STAGE)
    items = [module.dataset_item(case, fixture) for case in cases]
    results = [SimpleNamespace(item=item, output=output, evaluations=module.evaluate(
        output=output, **item)) for item in items for output in [answer(item)]]
    return {score.name: score.value for score in module.summarize(item_results=results)}


def verdict(item, target, tests=(), instructions='') -> dict:
    return {'target': target, 'tests': [{'class_name': 'tests', 'name': name} for name in tests],
            'instructions': instructions, 'summary': ''}


def test_blaming_one_side_every_time_does_not_pass():
    """Nor does repeating what the repair is told anyway: which tests failed."""
    def blame(side):
        return summary(diagnosis, lambda item: verdict(
            item, side, item['input']['failing'] if side == 'tests' else (),
            f'Correct {", ".join(item["input"]["failing"])}.'))

    for side in diagnosis.SIDES:
        scores = blame(side)
        assert scores['pass_rate'] == 0
        assert 0.3 < scores['accuracy'] < 0.7


def test_naming_every_failing_test_is_not_naming_the_wrong_ones():
    case = next(case for case in fixtures.load_cases('diagnosis')[1]
                if case['id'] == 'mixed-loud-crash')
    item = diagnosis.dataset_item(case, 'rooms')
    instructions = 'Expect 422; drop the order; names may be duplicates.'

    def scores(tests):
        return {score.name: score.value for score in diagnosis.evaluate(
            output=verdict(item, 'tests', tests, instructions), **item)}

    assert scores(case['expected']['tests'])['passed'] == 1
    assert scores(case['failing'])['passed'] == 0
    assert scores(case['expected']['tests'][:2])['passed'] == 0


def test_instructions_that_leave_out_a_defect_do_not_pass():
    case = next(case for case in fixtures.load_cases('diagnosis')[1]
                if case['id'] == 'impl-three-defects')
    item = diagnosis.dataset_item(case, 'rooms')
    two = 'Accept a name of 100 characters and an end_hour of 24.'
    for instructions, passed, covered in (
            (two, 0, 2 / 3), (f'{two} DELETE of an unknown booking answers 404.', 1, 1)):
        scores = {score.name: score.value for score in diagnosis.evaluate(
            output=verdict(item, 'implementation', (), instructions), **item)}
        assert (scores['passed'], scores['defects_covered']) == (passed, pytest.approx(covered))


@pytest.mark.parametrize('route', ('contract', 'component', 'unobservable', 'already_met'))
def test_routing_everything_one_way_does_not_pass(route):
    scores = summary(routing, lambda item: {'routes': {
        requirement: {'route': route, 'evidence': ['src/rooms/main.py:1']}
        for requirement in item['expected_output']}})
    assert scores['pass_rate'] == 0
    assert scores['accuracy'] < 0.6


@pytest.mark.parametrize('cited, value', (
    ('src/rooms/store.py:41', 1), ('repository/src/rooms/store.py:30-50', 1),
    ('src/rooms/store.py:1-3', 0), ('src/rooms/store.py', 0), ('README.md:41', 0)))
def test_evidence_has_to_point_at_the_code_that_meets_the_criterion(cited, value):
    expected = {'FR-1': {'route': 'already_met', 'evidence': [
        {'file': 'src/rooms/store.py', 'first': 39, 'last': 41}]}}
    scores = {score.name: score.value for score in routing.evaluate(
        output={'routes': {'FR-1': {'route': 'already_met', 'evidence': [cited]}}},
        expected_output=expected)}
    assert scores['evidence_cited'] == value


def credentials_missing() -> ApplicationError:
    error = ApplicationError('Set ANTHROPIC_API_KEY', type='routing')
    error.__cause__ = AgentCredentialsError('Set ANTHROPIC_API_KEY')
    return error


@pytest.mark.parametrize('error, not_run', (
    (RuntimeError('Diagnosis did not produce a verdict'), False),
    (ApplicationError('The stubs do not match the code'), False),
    (RuntimeError('Routing agent exited with code 1. Log: x\nRuntimeError: Routing exceeded '
                  'the tool-turn limit'), False),
    (RuntimeError('Routing agent exited with code 1. Log: x\nAPIConnectionError'), True),
    (RuntimeError('Docker create failed: no space left on device'), True),
    (fixtures.FixtureError('The fixture service did not start'), True),
    (credentials_missing(), True)), ids=lambda value: str(value)[:40])
def test_only_what_the_agent_did_counts_against_it(error, not_run):
    assert scoring.not_run(error) is not_run


def test_a_run_that_did_not_take_place_is_left_out_of_the_scores(monkeypatch, tmp_path):
    """Beside a run that passed and one that failed, of the same case: half passed, the
    case is unstable, and a third of the runs is reported missing."""
    outcomes = iter([verdict(None, 'implementation', (), 'It answers 200.'),
                     verdict(None, 'tests'), RuntimeError('Docker create failed')])

    async def run(*_):
        outcome = next(outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(diagnosis, 'run', run)
    monkeypatch.setattr(cli, 'RESULTS', tmp_path)
    case = fixtures.load_cases('diagnosis')[1][0]
    item = diagnosis.dataset_item(case, 'rooms')
    task = cli.make_task('diagnosis', {case['id']: case}, 'rooms', keep=False)
    results = asyncio.run(cli.run_local('diagnosis', [item] * 3, task, concurrency=1))
    scores = {score.name: score.value
              for score in diagnosis.summarize(item_results=results)}
    assert (scores['pass_rate'], scores['accuracy'], scores['unstable']) == (0.5, 0.5, 1)
    assert scores['completed'] == pytest.approx(2 / 3)
    assert not any(case['id'] in result.output['session_id'] for result in results)
