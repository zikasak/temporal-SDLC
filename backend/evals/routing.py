"""Eval of the routing stage: for each criterion of a change, does it choose the suite that
can prove it?

A wrong route is costly two ways. `unobservable` and `already_met` stop the delivery and
send the user to rephrase a criterion that was fine; any other wrong route sends the
criterion to a test author who cannot write its test. Each case is a change's brief over
the fixture, which its `mutations` may change first, with the route each criterion should
get (`route`) and the others a careful reader may also defend (`acceptable`).

The labels HTTP decides are proved, not asserted: each `contract` and `already_met`
criterion has a probe in cases/probes/<case>.py, a contract test of it that fails against
the case's service as it is, or passes. The stage runs as production runs it
(app.routing.activities.run_routing), including the host's checks of the component
contract it writes, so a routing those checks reject scores as no routing."""
import re
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any

from langfuse import Evaluation

from app.agent_workflows.host import session_language
from app.github.checkout import CHECKOUT_DIR, TESTS_DIR
from app.routing.activities import prepare_routing, run_routing
from app.routing.parts import component_parts
from evals import fixtures, scoring

STAGE = 'routing'
# The routes that stop the delivery and ask the user to rephrase the criterion.
STOPPING = ('unobservable', 'already_met')
PROBES = fixtures.CASES / 'probes'
# What a probe of each route must do against the service as it is.
PROBED = {'contract': 'fail', 'already_met': 'pass'}
PLACE = re.compile(r'(?:\./|repository/)*(?P<file>[^:]+)(?::(?P<first>\d+)(?:-(?P<last>\d+))?)?')


def prepare(case: dict[str, Any], fixture: str, session_dir: Path) -> dict[str, Any]:
    repository = session_dir / CHECKOUT_DIR
    fixtures.checkout(fixture, repository, case.get('mutations', ()))
    return {**fixtures.contract(repository),
            'brief': fixtures.brief(repository, case['requirements'])}


async def run(case: dict[str, Any], fixture: str, session_id: str,
              session_dir: Path) -> dict[str, Any]:
    result = await run_routing(session_id, prepare(case, fixture, session_dir))
    if 'provider_limit' in result:
        return {'error': f'The provider refused the agent: {result["provider_limit"]}',
                scoring.NOT_RUN: True}
    if 'questions' in result:
        return {'error': 'The routing asked the user instead of deciding',
                'questions': result['questions']}
    return {'routes': {requirement: {key: route[key] for key in
                                     ('route', 'reason', 'seam', 'evidence', 'suggestion')
                                     if key in route}
                       for requirement, route in result['routes'].items()}}


def dataset_item(case: dict[str, Any], fixture: str) -> dict[str, Any]:
    """The case's item, its evidence as lines of the case's own repository."""
    with tempfile.TemporaryDirectory() as temporary:
        repository = Path(temporary) / CHECKOUT_DIR
        fixtures.checkout(fixture, repository, case.get('mutations', ()))
        expected = {
            requirement: {**label, **({'evidence': [
                fixtures.lines_of(repository, place) for place in label['evidence']]}
                if 'evidence' in label else {})}
            for requirement, label in case['expected'].items()}
    return {'input': {'case': case['id'], 'description': case['description'],
                      'requirements': [{key: item[key] for key in ('id', 'title', 'description')}
                                       for item in case['requirements']]},
            'expected_output': expected,
            'metadata': {'pattern': case['pattern'], 'requirements': len(case['requirements'])}}


def acceptable(expected: dict[str, Any]) -> list[str]:
    return expected.get('acceptable') or [expected['route']]


def _cites(evidence: list[str], places: list[dict[str, Any]]) -> bool:
    """Whether any cited `path:line` or `path:first-last` overlaps a place that meets the
    criterion. A path without lines points the user at nothing, and cites nothing."""
    for cited in evidence:
        found = PLACE.fullmatch(cited.strip())
        if not found or not found['first']:
            continue
        first = int(found['first'])
        last = int(found['last'] or first)
        if any(found['file'] == place['file'] and first <= place['last']
               and place['first'] <= last for place in places):
            return True
    return False


def evaluate(*, output: Any, expected_output: dict[str, Any], **_: Any) -> list[Evaluation]:
    """`routing_valid`: the stage routed the brief at all, past the host's checks.
    `route_accuracy`: the share of criteria given an acceptable route. `wrong_stops`: how
    many criteria it wrongly sent back to the user (unobservable or already_met).
    `evidence_cited`: of the criteria rightly found already met, the share whose evidence
    points at lines that meet them, which helps the user but decides nothing.
    `passed`: every criterion has an acceptable route."""
    if skips := scoring.skipped(output):
        return skips
    routes = output.get('routes')
    if output.get('error') or not isinstance(routes, dict):
        return [Evaluation(name='passed', value=0.0),
                Evaluation(name='routing_valid', value=0.0,
                           comment=str(output.get('error'))[:500]),
                Evaluation(name='route_accuracy', value=0.0, comment='No routing')]
    wrong, stops, cited = [], [], []
    for requirement, expected in expected_output.items():
        chosen = (routes.get(requirement) or {}).get('route')
        if chosen not in acceptable(expected):
            wrong.append(f'{requirement}: {chosen} (expected {expected["route"]})')
            if chosen in STOPPING:
                stops.append(requirement)
        elif chosen == 'already_met':
            cited.append(_cites(routes[requirement].get('evidence') or [],
                                expected['evidence']))
    scores = [Evaluation(name='passed', value=float(not wrong)),
              Evaluation(name='routing_valid', value=1.0),
              Evaluation(name='route_accuracy', value=1 - len(wrong) / len(expected_output),
                         comment='; '.join(wrong) or 'all acceptable'),
              Evaluation(name='wrong_stops', value=float(len(stops)),
                         comment=', '.join(stops) or None)]
    if cited:
        scores.append(Evaluation(name='evidence_cited', value=sum(cited) / len(cited)))
    return scores


def summarize(*, item_results: list[Any], **_: Any) -> list[Evaluation]:
    """What scoring.summarize says, and, over every criterion of every case that ran:
    accuracy, recall of each expected route (so that a stage that routes everything
    `contract` cannot look good), and the share of the criteria that should not stop the
    delivery that did."""
    hits: Counter[str] = Counter()
    totals: Counter[str] = Counter()
    confusion: Counter[tuple[str, str]] = Counter()
    going = stopped = 0
    for result in item_results:
        if scoring.skipped(result.output):
            continue
        routes = result.output.get('routes') or {}
        for requirement, expected in scoring.attribute(result.item, 'expected_output').items():
            chosen = (routes.get(requirement) or {}).get('route') or 'none'
            totals[expected['route']] += 1
            hits[expected['route']] += chosen in acceptable(expected)
            confusion[(expected['route'], chosen)] += 1
            if not set(acceptable(expected)) & set(STOPPING):
                going += 1
                stopped += chosen in STOPPING
    scores = scoring.summarize(item_results)
    if count := sum(totals.values()):
        matrix = '; '.join(f'{expected}->{chosen}: {number}'
                           for (expected, chosen), number in sorted(confusion.items()))
        scores.append(Evaluation(name='accuracy', value=sum(hits.values()) / count,
                                 comment=f'{count} criteria. Expected->chosen: {matrix}'))
    scores += [Evaluation(name=f'recall_{route}', value=hits[route] / totals[route],
                          comment=f'{totals[route]} criteria') for route in sorted(totals)]
    if going:
        scores.append(Evaluation(name='wrong_stop_rate', value=stopped / going,
                                 comment=f'{stopped} of {going} criteria'))
    return [*scores, *scoring.rate('validity', item_results, 'routing_valid'),
            *scoring.rate('evidence_cited', item_results, 'evidence_cited')]


def _check_probes(case: dict[str, Any], repository: Path, work: Path) -> None:
    """Run the probes of the case's criteria beside its repository's own contract tests:
    those that HTTP shows missing fail, on an assertion, those already met pass, and so
    does everything the repository tests today."""
    where = f'Case {case["id"]}'
    probes = {f'test_{requirement}'.replace('-', '_').lower(): PROBED[expected['route']]
              for requirement, expected in case['expected'].items()
              if expected['route'] in PROBED}
    file = PROBES / f'{case["id"]}.py'
    source = file.read_text() if file.is_file() else ''
    if unmatched := set(re.findall(r'(?m)^def (test_\w+)', source)) ^ set(probes):
        raise fixtures.FixtureError(f'{where}: probes and labels do not match: '
                                    f'{sorted(unmatched)}')
    (repository / TESTS_DIR / 'tests' / 'test_probes.py').write_text(source)
    summary, _ = fixtures.run_suite(repository, work / 'probes')
    failed = {item['name']: item['message'] for item in summary['test_failures']}
    red = {name for name, outcome in probes.items() if outcome == 'fail'}
    if set(failed) != red:
        raise fixtures.FixtureError(f'{where}: the tests {sorted(set(failed) ^ red)} do not say '
                                    'what the labels do')
    if broken := sorted(name for name, message in failed.items()
                        if 'assert' not in message.lower()):
        raise fixtures.FixtureError(f'{where}: the probes {broken} are broken themselves')


def check(case: dict[str, Any], fixture: str, work: Path) -> None:
    """Without an agent: the case's labels fit its brief and are proved by its probes, and
    nothing the agent would read gives them away."""
    where = f'Case {case["id"]}'
    ids = [item['id'] for item in case['requirements']]
    if sorted(ids) != sorted(case['expected']):
        raise fixtures.FixtureError(f'{where}: the labels do not match its criteria')
    for requirement, expected in case['expected'].items():
        if expected['route'] not in acceptable(expected):
            raise fixtures.FixtureError(f'{where}: {requirement}\'s route is not among its '
                                        'acceptable ones')
        if 'already_met' in acceptable(expected) and not expected.get('evidence'):
            raise fixtures.FixtureError(f'{where}: {requirement} names no evidence')
    dataset_item(case, fixture)  # its evidence is in the code
    session_dir = work / 'session'
    context = prepare(case, fixture, session_dir)
    language = session_language(context['language'])
    with tempfile.TemporaryDirectory() as temporary:
        prepare_routing(language, session_dir, context, Path(temporary),
                        component_parts(language, session_dir / CHECKOUT_DIR))
        fixtures.check_unmarked(Path(temporary), case['id'], session_dir)
    _check_probes(case, session_dir / CHECKOUT_DIR, work)
