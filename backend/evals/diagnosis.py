"""Eval of the diagnosis stage: given a failed verification, does it condemn the side that
is really wrong, and, when that is the tests, exactly the tests that are wrong?

Each case breaks the fixture on purpose (app.diagnosis.agent's own list of what makes
either side wrong), so its label holds by construction. The stage runs as production runs
it (app.diagnosis.activities.run_diagnosis) over a session laid out as a delivery leaves
it: the service, the contract tests and the failed run."""
import shutil
from pathlib import Path
from typing import Any

from langfuse import Evaluation

from app.config import GENERATED_CODE_DIR
from app.diagnosis.activities import run_diagnosis
from app.github.checkout import CHECKOUT_DIR, TESTS_DIR
from evals import fixtures

STAGE = 'diagnosis'
SIDES = ('implementation', 'tests')


def _verified(case: dict[str, Any], fixture: str, session_id: str,
              session_dir: Path) -> dict[str, Any]:
    """The case's checkout in the session, verified: refused unless exactly the tests the
    case lists fail, and every test it calls wrong is among them."""
    repository = session_dir / CHECKOUT_DIR
    fixtures.checkout(fixture, repository, case['mutations'])
    verification = fixtures.failed_run(session_id, session_dir, repository)
    failing = fixtures.failing_names(verification)
    if failing != set(case['failing']):
        raise fixtures.FixtureError(
            f'Case {case["id"]}: expected failures {sorted(case["failing"])}, got '
            f'{sorted(failing)}')
    expected = case['expected']
    if expected['target'] == 'tests' and not set(expected['tests']) <= failing:
        raise fixtures.FixtureError(f'Case {case["id"]}: a wrong test it names did not fail')
    return verification


def prepare(case: dict[str, Any], fixture: str, session_id: str) -> dict[str, Any]:
    """The session of a delivery whose verification failed as the case says, and the
    stage's context."""
    session_dir = GENERATED_CODE_DIR / session_id
    verification = _verified(case, fixture, session_id, session_dir)
    repository = session_dir / CHECKOUT_DIR
    shutil.copytree(repository, session_dir / 'implementation' / 'service',
                    ignore=shutil.ignore_patterns(TESTS_DIR))
    shutil.copytree(repository / TESTS_DIR, session_dir / 'tests' / 'suite')
    context = {**fixtures.contract(fixture), 'verification': verification}
    if case.get('brief'):
        context['brief'] = fixtures.brief(fixture, case['brief']['requirements'],
                                          case['brief'].get('retired', ()))
    return context


async def run(case: dict[str, Any], fixture: str, session_id: str) -> dict[str, Any]:
    context = prepare(case, fixture, session_id)
    result = await run_diagnosis(session_id, context)
    if 'questions' in result:
        # A paused diagnosis is no verdict; the eval never answers.
        return {'error': 'The diagnosis asked the user instead of deciding',
                'questions': result['questions']}
    return {key: result.get(key) for key in ('target', 'tests', 'summary', 'instructions',
                                             'suite')}


def dataset_item(case: dict[str, Any]) -> dict[str, Any]:
    return {'input': {'case': case['id'], 'description': case['description'],
                      'failing': case['failing'], 'brief': bool(case.get('brief')),
                      'mentions': case.get('mentions') or []},
            'expected_output': case['expected'],
            'metadata': {'truth': case['expected']['target'],
                         'failures': len(case['failing'])}}


def _f1(found: set[str], expected: set[str]) -> float:
    if not found and not expected:
        return 1.0
    hits = len(found & expected)
    if not hits:
        return 0.0
    precision, recall = hits / len(found), hits / len(expected)
    return 2 * precision * recall / (precision + recall)


def evaluate(*, output: Any, expected_output: dict[str, Any], input: dict[str, Any] | None = None,
             **_: Any) -> list[Evaluation]:
    """`verdict_valid`: the stage gave a verdict at all. `target_correct`: it chose the
    side that is wrong. `broken_tests_f1`: when the tests are wrong and it said so, how
    well the tests it named match those that are wrong; a repair may change only those.
    `instructions_grounded`: its instructions name what the case says the repair needs."""
    output = output if isinstance(output, dict) else {'error': str(output)}
    if output.get('error') or output.get('target') not in SIDES:
        return [Evaluation(name='verdict_valid', value=0.0, comment=str(output.get('error'))[:500]),
                Evaluation(name='target_correct', value=0.0, comment='No verdict')]
    truth = expected_output['target']
    scores = [Evaluation(name='verdict_valid', value=1.0),
              Evaluation(name='target_correct', value=float(output['target'] == truth),
                         comment=f'chose {output["target"]}, truth {truth}')]
    if truth == 'tests' and output['target'] == 'tests':
        named = {item['name'] for item in output.get('tests') or []}
        expected = set(expected_output['tests'])
        scores.append(Evaluation(
            name='broken_tests_f1', value=_f1(named, expected),
            comment=f'named {sorted(named)}, wrong {sorted(expected)}'))
    mentions = (input or {}).get('mentions')
    if mentions and output['target'] == truth:
        text = f'{output.get("instructions") or ""} {output.get("summary") or ""}'.lower()
        found = [word for word in mentions if word.lower() in text]
        scores.append(Evaluation(name='instructions_grounded',
                                 value=len(found) / len(mentions),
                                 comment=f'mentions {found} of {mentions}'))
    return scores


def summarize(*, item_results: list[Any], **_: Any) -> list[Evaluation]:
    """Accuracy over all cases and over each true side, so that a stage that always
    blames one side cannot look good; and how often it gave no verdict at all."""
    rows = []
    for result in item_results:
        expected = getattr(result.item, 'expected_output', None) or result.item.get(
            'expected_output')
        values = {score.name: score.value for score in result.evaluations}
        rows.append((expected['target'], values))
    scores = []

    def mean(name: str, selected) -> float | None:
        found = [scores[name] for _, scores in selected if name in scores]
        return sum(found) / len(found) if found else None

    for name, selected in (('accuracy', rows),
                           *((f'accuracy_{side}', [row for row in rows if row[0] == side])
                             for side in SIDES)):
        value = mean('target_correct', selected)
        if value is not None:
            scores.append(Evaluation(name=name, value=value,
                                     comment=f'{len(selected)} cases'))
    for name, score in (('validity', 'verdict_valid'), ('broken_tests_f1', 'broken_tests_f1')):
        value = mean(score, rows)
        if value is not None:
            scores.append(Evaluation(name=name, value=value))
    return scores


def cleanup(session_id: str) -> None:
    shutil.rmtree(GENERATED_CODE_DIR / session_id, ignore_errors=True)


def check(case: dict[str, Any], fixture: str, work: Path) -> None:
    """The case's mutations apply and fail exactly the tests it lists, without an agent."""
    _verified(case, fixture, 'check', work)
