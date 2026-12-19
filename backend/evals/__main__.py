"""Run the evals of the pipeline's LLM stages. See evals/README.md.

    python -m evals check [diagnosis|routing]
    python -m evals run diagnosis|routing [--case ID ...] [--model ADAPTER:MODEL[:THINKING]]
                                          [--name NAME] [--concurrency N] [--local] [--keep]
"""
import argparse
import asyncio
import json
import os
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from evals import diagnosis, fixtures, routing

STAGES = {module.STAGE: module for module in (diagnosis, routing)}
RESULTS = Path(__file__).resolve().parents[1] / 'data' / 'evals'


def dataset_name(stage: str) -> str:
    return f'evals/{stage}'


def item_id(stage: str, case_id: str) -> str:
    return f'{stage}-{case_id}'


def check(stages: list[str]) -> int:
    """The fixtures and every case's label, without an agent or a model."""
    failed = 0
    for stage in stages:
        module = STAGES[stage]
        fixture, cases = fixtures.load_cases(stage)
        fixtures.check_fixture(fixture)
        for case in cases:
            with tempfile.TemporaryDirectory() as work:
                try:
                    module.check(case, fixture, Path(work))
                    print(f'ok    {stage}/{case["id"]}')
                except fixtures.FixtureError as exc:
                    failed += 1
                    print(f'FAIL  {stage}/{case["id"]}: {exc}')
    return 1 if failed else 0


def override_model(spec: str, thinking: str) -> None:
    """Run every agent with `spec` (adapter:model) instead of the saved settings of its
    stage, so that models can be compared on the same cases."""
    from app import docker_agents
    from app.settings.models import ModelSettings

    adapter, _, model = spec.partition(':')
    settings = ModelSettings.model_validate(
        {'adapter': adapter, 'model': model, 'thinking_level': thinking})

    async def chosen(_workflow_type: str) -> ModelSettings:
        return settings
    docker_agents.get_workflow_settings = chosen


def make_task(stage: str, cases: dict[str, dict[str, Any]], fixture: str, keep: bool):
    module = STAGES[stage]

    async def task(*, item: Any, **_: Any) -> dict[str, Any]:
        data = item.input if hasattr(item, 'input') else item['input']
        case = cases.get(data['case'])
        if case is None:
            return {'error': f'No local case {data["case"]}'}
        session_id = f'eval-{stage}-{case["id"]}-{uuid.uuid4().hex[:8]}'
        started = time.monotonic()
        try:
            output = await module.run(case, fixture, session_id)
        except Exception as exc:  # noqa: BLE001 - a failed run is scored, not raised
            output = {'error': f'{type(exc).__name__}: {exc}'[:2000]}
        finally:
            if not keep:
                module.cleanup(session_id)
        return {**output, 'session_id': session_id,
                'seconds': round(time.monotonic() - started, 1)}
    return task


@dataclass
class LocalResult:
    item: dict[str, Any]
    output: Any
    evaluations: list[Any] = field(default_factory=list)


async def run_local(stage: str, items: list[dict[str, Any]], task, concurrency: int):
    """The experiment without Langfuse: the same task, evaluators and summary."""
    module = STAGES[stage]
    limit = asyncio.Semaphore(concurrency)

    async def one(item: dict[str, Any]) -> LocalResult:
        async with limit:
            output = await task(item=item)
        return LocalResult(item, output, module.evaluate(
            input=item['input'], output=output, expected_output=item['expected_output']))

    results = await asyncio.gather(*(one(item) for item in items))
    return results, module.summarize(item_results=results)


def sync_dataset(client, stage: str, items: dict[str, dict[str, Any]]) -> list[Any]:
    """Upsert the local cases into the stage's Langfuse dataset, archive the items no case
    has any more, and return the dataset's items for these cases."""
    name = dataset_name(stage)
    client.create_dataset(name=name, description=(
        f'Cases of the {stage} stage, built from backend/evals/cases/{stage}.json. The '
        'input names a local case; the fixture it breaks lives in backend/evals.'))
    for identifier, item in items.items():
        client.create_dataset_item(dataset_name=name, id=identifier, **item)
    dataset = client.get_dataset(name)
    for stale in dataset.items:
        if stale.id not in items and str(stale.status).upper().endswith('ACTIVE'):
            client.create_dataset_item(dataset_name=name, id=stale.id, input=stale.input,
                                       expected_output=stale.expected_output,
                                       metadata=stale.metadata, status='ARCHIVED')
    return [item for item in dataset.items if item.id in items]


def report(stage: str, results: list[Any], summary: list[Any], name: str) -> None:
    print(f'\n{stage} — {name}')
    for result in results:
        data = result.item.input if hasattr(result.item, 'input') else result.item['input']
        values = ', '.join(f'{score.name}={score.value:g}' for score in result.evaluations
                           if isinstance(score.value, (int, float)))
        error = (result.output or {}).get('error') if isinstance(result.output, dict) else None
        print(f'  {data["case"]:<32} {values}' + (f'\n      error: {error[:300]}' if error else ''))
    for score in summary:
        print(f'  {score.name:<28} {score.value:.3f}  {score.comment or ""}')
    RESULTS.mkdir(parents=True, exist_ok=True)
    path = RESULTS / f'{stage}-{time.strftime("%Y%m%d-%H%M%S")}.json'
    path.write_text(json.dumps({
        'name': name, 'stage': stage,
        'summary': [{'name': score.name, 'value': score.value, 'comment': score.comment}
                    for score in summary],
        'items': [{'input': result.item.input if hasattr(result.item, 'input')
                   else result.item['input'], 'output': result.output,
                   'scores': [{'name': score.name, 'value': score.value,
                               'comment': score.comment} for score in result.evaluations]}
                  for result in results]}, indent=2, default=str))
    print(f'  results: {path}')


def run(args: argparse.Namespace) -> int:
    from app.tracing import tracing_client

    stage = args.stage
    module = STAGES[stage]
    fixture, cases = fixtures.load_cases(stage)
    if args.case:
        unknown = set(args.case) - {case['id'] for case in cases}
        if unknown:
            sys.exit(f'Unknown cases: {", ".join(sorted(unknown))}')
        cases = [case for case in cases if case['id'] in args.case]
    if args.model:
        override_model(args.model, args.thinking)
    by_id = {case['id']: case for case in cases}
    task = make_task(stage, by_id, fixture, args.keep)
    items = {item_id(stage, case['id']): module.dataset_item(case) for case in cases}
    name = args.name or f'{stage} {args.model or "saved settings"}'
    client = None if args.local else tracing_client()
    if client is None:
        if not args.local:
            print('Langfuse is not configured: running locally, nothing is uploaded.')
        results, summary = asyncio.run(run_local(stage, list(items.values()), task,
                                                 args.concurrency))
        report(stage, results, summary, name)
        return 0
    # Every case is synced, so the dataset stays whole when a run takes only some.
    synced = sync_dataset(client, stage, {item_id(stage, case['id']): module.dataset_item(case)
                                          for case in fixtures.load_cases(stage)[1]})
    data = [item for item in synced if item.id in items]
    result = client.run_experiment(
        name=name, description=f'Eval of the {stage} stage over backend/evals/cases.',
        data=data, task=task, evaluators=[module.evaluate],
        run_evaluators=[module.summarize], max_concurrency=args.concurrency,
        metadata={'stage': stage, 'model': args.model or 'saved settings',
                  'thinking': args.thinking})
    client.flush()
    report(stage, result.item_results, result.run_evaluations, name)
    if result.experiment_url:
        print(f'  langfuse: {result.experiment_url}')
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog='python -m evals')
    commands = parser.add_subparsers(dest='command', required=True)
    checking = commands.add_parser('check', help='check the fixtures and labels, no agents')
    checking.add_argument('stages', nargs='*', metavar='stage', help=', '.join(STAGES))
    running = commands.add_parser('run', help='run a stage over its cases')
    running.add_argument('stage', choices=list(STAGES))
    running.add_argument('--case', action='append', help='only this case (repeatable)')
    running.add_argument('--model', help='adapter:model instead of the saved settings, '
                         'e.g. openai:gpt-5.5 or pi:anthropic/claude-sonnet-5')
    running.add_argument('--thinking', default='default', help='thinking level with --model')
    running.add_argument('--name', help='the experiment run name')
    running.add_argument('--concurrency', type=int, default=2,
                         help='agents at once; each takes up to 4 GB and two CPUs')
    running.add_argument('--local', action='store_true', help='do not use Langfuse')
    running.add_argument('--keep', action='store_true',
                         help='keep each session directory for inspection')
    args = parser.parse_args()
    if args.command == 'check' or args.local:
        # Before the application reads it: neither the run nor its agents send traces.
        os.environ['LANGFUSE_TRACING_ENABLED'] = 'false'
    if args.command == 'check':
        unknown = set(args.stages) - set(STAGES)
        if unknown:
            parser.error(f'unknown stages: {", ".join(sorted(unknown))}')
        return check(args.stages or list(STAGES))
    return run(args)


if __name__ == '__main__':
    sys.exit(main())
