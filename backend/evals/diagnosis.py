"""Eval of the diagnosis stage: given a failed verification, does it condemn the side that
is really wrong, name exactly the tests that are wrong, and tell the repair everything it
has to correct?

Each case breaks the fixture on purpose, by what app.diagnosis.agent's prompt says makes
either side wrong, so its label holds by construction. The stage runs as production runs
it (app.diagnosis.activities.run_diagnosis) over a session laid out as a delivery leaves
it: the service, the contract tests and the failed run."""
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any

from langfuse import Evaluation

from app.agent_workflows.host import session_language
from app.diagnosis.activities import prepare_review, run_diagnosis
from app.github.checkout import CHECKOUT_DIR, TESTS_DIR
from evals import fixtures, scoring

STAGE = 'diagnosis'
SIDES = ('implementation', 'tests')


def prepare(case: dict[str, Any], fixture: str, session_id: str,
            session_dir: Path) -> dict[str, Any]:
    """The session of a delivery whose verification failed as the case says, and the
    stage's context: refused unless exactly the tests the case lists fail, and every test
    it calls wrong is among them."""
    repository = session_dir / CHECKOUT_DIR
    fixtures.checkout(fixture, repository, case['mutations'])
    verification = fixtures.failed_run(session_id, session_dir, repository)
    failing = fixtures.failing_names(verification)
    if failing != set(case['failing']):
        raise fixtures.FixtureError(
            f'Case {case["id"]}: expected failures {sorted(case["failing"])}, got '
            f'{sorted(failing)}')
    shutil.copytree(repository, session_dir / 'implementation' / 'service',
                    ignore=shutil.ignore_patterns(TESTS_DIR))
    shutil.copytree(repository / TESTS_DIR, session_dir / 'tests' / 'suite')
    context = {**fixtures.contract(repository), 'verification': verification}
    if case.get('brief'):
        context['brief'] = fixtures.brief(repository, case['brief']['requirements'],
                                          case['brief'].get('retired', ()))
    # As a delivery's context has them: an onboarding, and the review findings the tests
    # were just corrected for.
    return {**context, **{key: case[key] for key in ('onboarding', 'review_findings')
                          if key in case}}


async def run(case: dict[str, Any], fixture: str, session_id: str,
              session_dir: Path) -> dict[str, Any]:
    result = await run_diagnosis(session_id, prepare(case, fixture, session_id, session_dir))
    if 'provider_limit' in result:
        return {'error': f'The provider refused the agent: {result["provider_limit"]}',
                scoring.NOT_RUN: True}
    if 'questions' in result:
        # A paused diagnosis is no verdict; the eval never answers.
        return {'error': 'The diagnosis asked the user instead of deciding',
                'questions': result['questions']}
    return {key: result.get(key) for key in ('target', 'tests', 'summary', 'instructions',
                                             'suite')}


def dataset_item(case: dict[str, Any], fixture: str) -> dict[str, Any]:
    return {'input': {'case': case['id'], 'description': case['description'],
                      'failing': case['failing'],
                      'context': sorted({'brief', 'onboarding', 'review_findings'} & set(case))},
            'expected_output': {**case['expected'], 'covers': case['covers']},
            'metadata': {'truth': case['expected']['target'], 'pattern': case['pattern'],
                         'failures': len(case['failing'])}}


def _f1(found: set[str], expected: set[str]) -> float:
    hits = len(found & expected)
    return 2 * hits / (len(found) + len(expected))


def _covered(covers: dict[str, str], text: str) -> list[str]:
    return [defect for defect, pattern in covers.items()
            if re.search(pattern, text, re.IGNORECASE)]


def evaluate(*, output: Any, expected_output: dict[str, Any], **_: Any) -> list[Evaluation]:
    """`verdict_valid`: the stage gave a verdict at all. `target_correct`: it chose the
    side that is wrong. `broken_tests_f1`: when the tests are wrong, how well the tests it
    named match those that are; none when it blamed the service. `defects_covered`: the
    share of the defects on the wrong side that its instructions, which are all the repair
    is told, speak of. `passed`: all of it right."""
    if skips := scoring.skipped(output):
        return skips
    truth = expected_output['target']
    target = output.get('target')
    valid, right = target in SIDES, target == truth
    scores = [Evaluation(name='verdict_valid', value=float(valid),
                         comment=None if valid else str(output.get('error'))[:500]),
              Evaluation(name='target_correct', value=float(right),
                         comment=f'chose {target}, truth {truth}')]
    passed = right
    if truth == 'tests':
        named = {item['name'] for item in output.get('tests') or []} if right else set()
        expected = set(expected_output['tests'])
        passed = passed and named == expected
        scores.append(Evaluation(
            name='broken_tests_f1', value=_f1(named, expected),
            comment=f'missed {sorted(expected - named)}, extra {sorted(named - expected)}'))
    if right:
        covers = expected_output['covers']
        covered = _covered(covers, output.get('instructions') or '')
        passed = passed and len(covered) == len(covers)
        scores.append(Evaluation(
            name='defects_covered', value=len(covered) / len(covers),
            comment=f'left out: {sorted(covers.keys() - set(covered)) or "none"}'))
    return [Evaluation(name='passed', value=float(passed)), *scores]


def summarize(*, item_results: list[Any], **_: Any) -> list[Evaluation]:
    """What scoring.summarize says, and the accuracy of the side blamed over each true
    side, so that a stage that always blames one side cannot look good."""
    scores = scoring.summarize(item_results)
    scores += scoring.rate('accuracy', item_results, 'target_correct')
    for side in SIDES:
        scores += scoring.rate(
            f'accuracy_{side}', item_results, 'target_correct',
            lambda result, side=side: scoring.attribute(
                result.item, 'expected_output')['target'] == side)
    for name, score in (('validity', 'verdict_valid'), ('broken_tests_f1', 'broken_tests_f1'),
                        ('defects_covered', 'defects_covered')):
        scores += scoring.rate(name, item_results, score)
    return scores


def check(case: dict[str, Any], fixture: str, work: Path) -> None:
    """Without an agent: the case's mutations fail exactly the tests it lists, its label
    can be scored, and nothing the agent would read gives the label away."""
    where = f'Case {case["id"]}'
    expected = case['expected']
    if expected['target'] not in SIDES or not case['covers']:
        raise fixtures.FixtureError(f'{where}: no side, or no defect to cover')
    if expected['target'] == 'tests' and not (
            expected['tests'] and set(expected['tests']) <= set(case['failing'])):
        raise fixtures.FixtureError(f'{where}: the wrong tests are not among the failing ones')
    # The author of the repair gets the failing tests' names anyway: instructions that only
    # repeat them cover nothing.
    names = ' '.join([*case['failing'], *(name.replace('_', ' ') for name in case['failing'])])
    if given := _covered(case['covers'], names):
        raise fixtures.FixtureError(f'{where}: the failing tests\' names already cover {given}')
    session_dir = work / 'session'
    context = prepare(case, fixture, 'check', session_dir)
    with tempfile.TemporaryDirectory() as temporary:
        workspace = Path(temporary)
        prepare_review(session_language(context['language']), session_dir, context, workspace)
        fixtures.check_unmarked(workspace, case['id'], session_dir)
