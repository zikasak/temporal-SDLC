"""Eval of the routing stage: for each criterion of a change, does it choose the suite that
can prove it?

A wrong route is costly two ways. `unobservable` and `already_met` stop the delivery and
send the user to rephrase a criterion that was fine; any other wrong route sends the
criterion to a test author who cannot write its test. Each case is a change's brief over
the fixture, with the route each criterion should get (`route`) and the others a careful
reader may also defend (`acceptable`). The stage runs as production runs it
(app.routing.activities.run_routing), including the host's checks of the component
contract it writes, so a routing those checks reject scores as no routing."""
import shutil
from collections import Counter
from typing import Any

from langfuse import Evaluation

from app.config import GENERATED_CODE_DIR
from app.github.checkout import CHECKOUT_DIR
from app.routing.activities import run_routing
from evals import fixtures

STAGE = 'routing'
# The routes that stop the delivery and ask the user to rephrase the criterion.
STOPPING = ('unobservable', 'already_met')


def prepare(case: dict[str, Any], fixture: str, session_id: str) -> dict[str, Any]:
    fixtures.checkout(fixture, GENERATED_CODE_DIR / session_id / CHECKOUT_DIR)
    return {**fixtures.contract(fixture),
            'brief': fixtures.brief(fixture, case['requirements'])}


async def run(case: dict[str, Any], fixture: str, session_id: str) -> dict[str, Any]:
    result = await run_routing(session_id, prepare(case, fixture, session_id))
    if 'questions' in result:
        return {'error': 'The routing asked the user instead of deciding',
                'questions': result['questions']}
    return {'routes': {requirement: {key: route[key] for key in
                                     ('route', 'reason', 'seam', 'evidence', 'suggestion')
                                     if key in route}
                       for requirement, route in result['routes'].items()}}


def dataset_item(case: dict[str, Any]) -> dict[str, Any]:
    return {'input': {'case': case['id'], 'description': case['description'],
                      'requirements': [{key: item[key] for key in ('id', 'title', 'description')}
                                       for item in case['requirements']]},
            'expected_output': case['expected'],
            'metadata': {'requirements': len(case['requirements'])}}


def acceptable(expected: dict[str, Any]) -> list[str]:
    return expected.get('acceptable') or [expected['route']]


def _cites(evidence: list[str], files: list[str]) -> bool:
    return any(place.split(':', 1)[0].lstrip('./') in files for place in evidence)


def evaluate(*, output: Any, expected_output: dict[str, Any], **_: Any) -> list[Evaluation]:
    """`routing_valid`: the stage routed the brief at all, past the host's checks.
    `route_accuracy`: the share of criteria given an acceptable route. `wrong_stops`: how
    many criteria it wrongly sent back to the user (unobservable or already_met).
    `evidence_cited`: of the criteria rightly found already met, the share whose evidence
    names the code that meets them."""
    output = output if isinstance(output, dict) else {'error': str(output)}
    routes = output.get('routes')
    if output.get('error') or not isinstance(routes, dict):
        return [Evaluation(name='routing_valid', value=0.0,
                           comment=str(output.get('error'))[:500]),
                Evaluation(name='route_accuracy', value=0.0, comment='No routing')]
    right, wrong, stops, cited = [], [], [], []
    for requirement, expected in expected_output.items():
        chosen = (routes.get(requirement) or {}).get('route')
        (right if chosen in acceptable(expected) else wrong).append(
            f'{requirement}: {chosen} (expected {expected["route"]})')
        if chosen in STOPPING and chosen not in acceptable(expected):
            stops.append(requirement)
        if chosen == expected['route'] == 'already_met' and expected.get('evidence'):
            cited.append(_cites(routes[requirement].get('evidence') or [],
                                expected['evidence']))
    scores = [Evaluation(name='routing_valid', value=1.0),
              Evaluation(name='route_accuracy', value=len(right) / len(expected_output),
                         comment='; '.join(wrong) or 'all acceptable'),
              Evaluation(name='wrong_stops', value=float(len(stops)),
                         comment=', '.join(stops) or None)]
    if cited:
        scores.append(Evaluation(name='evidence_cited', value=sum(cited) / len(cited)))
    return scores


def summarize(*, item_results: list[Any], **_: Any) -> list[Evaluation]:
    """Over every criterion of every case: accuracy, recall of each expected route (so a
    stage that routes everything `contract` cannot look good) and how many routings the
    stage or the host's checks failed."""
    hits: Counter[str] = Counter()
    totals: Counter[str] = Counter()
    confusion: Counter[tuple[str, str]] = Counter()
    valid = []
    for result in item_results:
        item = result.item
        expected_output = getattr(item, 'expected_output', None) or item.get('expected_output')
        output = result.output if isinstance(result.output, dict) else {}
        routes = output.get('routes') if not output.get('error') else None
        valid.append(isinstance(routes, dict))
        for requirement, expected in expected_output.items():
            chosen = ((routes or {}).get(requirement) or {}).get('route') or 'none'
            totals[expected['route']] += 1
            hits[expected['route']] += chosen in acceptable(expected)
            confusion[(expected['route'], chosen)] += 1
    count = sum(totals.values())
    matrix = '; '.join(f'{expected}->{chosen}: {number}'
                       for (expected, chosen), number in sorted(confusion.items()))
    scores = [Evaluation(name='accuracy', value=sum(hits.values()) / count if count else 0.0,
                         comment=f'{count} criteria. Expected->chosen: {matrix}'),
              Evaluation(name='validity', value=sum(valid) / len(valid) if valid else 0.0,
                         comment=f'{len(valid)} routings')]
    scores += [Evaluation(name=f'recall_{route}', value=hits[route] / totals[route],
                          comment=f'{totals[route]} criteria') for route in sorted(totals)]
    return scores


def cleanup(session_id: str) -> None:
    shutil.rmtree(GENERATED_CODE_DIR / session_id, ignore_errors=True)


def check(case: dict[str, Any], fixture: str, work: Any) -> None:
    """The case's brief and labels fit together and the fixture."""
    ids = [item['id'] for item in case['requirements']]
    if sorted(ids) != sorted(case['expected']):
        raise fixtures.FixtureError(f'Case {case["id"]}: the labels do not match its criteria')
    for requirement, expected in case['expected'].items():
        if expected['route'] not in acceptable(expected):
            raise fixtures.FixtureError(f'Case {case["id"]}: {requirement}\'s route is not '
                                        'among its acceptable ones')
        for path in expected.get('evidence') or []:
            if not (fixtures.FIXTURES / fixture / path).is_file():
                raise fixtures.FixtureError(f'Case {case["id"]}: no evidence file {path}')
