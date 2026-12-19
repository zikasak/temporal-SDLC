"""Run the evals of the pipeline's LLM stages. See evals/README.md.

    python -m evals check [diagnosis|routing]
    python -m evals run diagnosis|routing [--case ID ...] [--model ADAPTER:MODEL[:THINKING]]
                                          [--repeat N] [--name NAME] [--concurrency N]
                                          [--local] [--keep]

`run` exits with 1 when a case did not run (a provider's limit, Docker, the fixture): its
scores then cover only the others.
"""
import argparse
import asyncio
import json
import os
import shutil
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from app.config import GENERATED_CODE_DIR
from evals import diagnosis, fixtures, routing, scoring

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


async def chosen_model(stage: str) -> dict[str, Any]:
    """The model the stage's agent will run with, saved or given: a result that only says
    "saved settings" could not be compared with one after they changed."""
    from app import docker_agents

    return (await docker_agents.get_workflow_settings(cast(Any, stage))).model_dump(mode='json')


def make_task(stage: str, cases: dict[str, dict[str, Any]], fixture: str, keep: bool,
              run: str = ''):
    module = STAGES[stage]

    async def task(*, item: Any, **_: Any) -> dict[str, Any]:
        case = cases[scoring.attribute(item, 'input')['case']]
        # As a delivery's session is named: the ID reaches the agent's container, and a
        # case's own id tells its label.
        session_id = f'requirements-session-{uuid.uuid4().hex}'
        session_dir = GENERATED_CODE_DIR / session_id
        started = time.monotonic()
        try:
            output = await module.run(case, fixture, session_id, session_dir)
        except Exception as exc:  # noqa: BLE001 - a failed run is reported, not raised
            output = {'error': f'{type(exc).__name__}: {exc}'[:2000],
                      scoring.NOT_RUN: scoring.not_run(exc)}
        finally:
            if not keep:
                shutil.rmtree(session_dir, ignore_errors=True)
        output = {**output, 'session_id': session_id,
                  'seconds': round(time.monotonic() - started, 1)}
        # As it goes: a run that is stopped has still paid for what it finished.
        RESULTS.mkdir(parents=True, exist_ok=True)
        with (RESULTS / f'{stage}-outputs.jsonl').open('a') as outputs:
            outputs.write(json.dumps({'run': run, 'case': case['id'], 'output': output},
                                     default=str) + '\n')
        print(f'{stage}/{case["id"]}: {output["seconds"]} s', flush=True)
        return output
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

    return await asyncio.gather(*(one(item) for item in items))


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


def report(stage: str, results: list[Any], summary: list[Any], run: dict[str, Any]) -> None:
    """Print each case's runs and the summary over all of them, and keep them in a file."""
    print(f'\n{stage} — {run["name"]}')
    for case, passes in scoring.by_case(results).items():
        print(f'  {case:<32} {sum(passes):g}/{len(passes)} passed')
        for result in results:
            if scoring.attribute(result.item, 'input')['case'] != case:
                continue
            output = result.output if isinstance(result.output, dict) else {}
            if scoring.values(result).get('passed') != 1:
                wrong = '; '.join(f'{score.name}={score.value:g}'
                                  + (f' ({score.comment})' if score.comment else '')
                                  for score in result.evaluations if score.name != 'passed')
                print(f'      {output.get("session_id", "")}: {wrong}'[:600])
    print()
    for score in summary:
        print(f'  {score.name:<28} {score.value:.3f}  {score.comment or ""}')
    RESULTS.mkdir(parents=True, exist_ok=True)
    path = RESULTS / f'{stage}-{time.strftime("%Y%m%d-%H%M%S")}.json'
    path.write_text(json.dumps({
        **run, 'stage': stage,
        'summary': [{'name': score.name, 'value': score.value, 'comment': score.comment}
                    for score in summary],
        'items': [{'input': scoring.attribute(result.item, 'input'),
                   'expected_output': scoring.attribute(result.item, 'expected_output'),
                   'output': result.output,
                   'scores': [{'name': score.name, 'value': score.value,
                               'comment': score.comment} for score in result.evaluations]}
                  for result in results]}, indent=2, default=str))
    print(f'  results: {path}')


def run(args: argparse.Namespace) -> int:
    from app.tracing import tracing_client

    stage = args.stage
    module = STAGES[stage]
    fixture, cases = fixtures.load_cases(stage)
    by_id = {case['id']: case for case in cases}
    if unknown := set(args.case or ()) - set(by_id):
        sys.exit(f'Unknown cases: {", ".join(sorted(unknown))}')
    if args.model:
        override_model(args.model, args.thinking)
    model = asyncio.run(chosen_model(stage))
    items = {item_id(stage, case['id']): module.dataset_item(case, fixture) for case in cases}
    selected = [item_id(stage, case) for case in dict.fromkeys(args.case or by_id)]
    name = args.name or f'{stage} {model["adapter"]}:{model["model"]}'
    task = make_task(stage, by_id, fixture, args.keep, name)
    client = None if args.local else tracing_client()
    if client is None and not args.local:
        print('Langfuse is not configured: running locally, nothing is uploaded.')
    # Every case is synced, so the dataset stays whole when a run takes only some.
    synced = sync_dataset(client, stage, items) if client else []
    results: list[Any] = []
    for number in range(1, args.repeat + 1):
        if client is None:
            results += asyncio.run(run_local(stage, [items[item] for item in selected], task,
                                             args.concurrency))
            continue
        # Each repetition is an experiment of its own: one holds a case once.
        result = client.run_experiment(
            name=name if args.repeat == 1 else f'{name} {number}/{args.repeat}',
            description=f'Eval of the {stage} stage over backend/evals/cases.',
            data=[item for item in synced if item.id in selected], task=task,
            evaluators=[module.evaluate], run_evaluators=[module.summarize],
            max_concurrency=args.concurrency,
            metadata={'stage': stage, 'repeat': f'{number}/{args.repeat}',
                      **{key: str(value) for key, value in model.items()}})
        client.flush()
        results += result.item_results
        if result.experiment_url:
            print(f'  langfuse: {result.experiment_url}')
    report(stage, results, module.summarize(item_results=results),
           {'name': name, 'model': model, 'repeat': args.repeat})
    # The client drops an item whose task raised: it did not run either.
    missing = (args.repeat * len(selected)
               - sum('passed' in scoring.values(result) for result in results))
    if missing:
        print(f'\n{missing} runs did not take place and are not in the scores above.')
    return 1 if missing else 0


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
    running.add_argument('--repeat', type=int, default=1, metavar='N',
                         help='run each case N times: one pass can be luck')
    running.add_argument('--name', help='the experiment run name')
    running.add_argument('--concurrency', type=int, default=2,
                         help='agents at once; each takes up to 4 GB and two CPUs')
    running.add_argument('--local', action='store_true', help='do not use Langfuse')
    running.add_argument('--keep', action='store_true',
                         help='keep each session directory for inspection')
    args = parser.parse_args()
    if args.command == 'run' and args.repeat < 1:
        parser.error('--repeat takes at least 1')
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
