# Evals

Evals of the pipeline's LLM stages: cases with known right answers, run through the
stage's production code path (`run_diagnosis`, `run_routing`) and scored. They answer
"is this model or prompt good at this stage?", which the unit tests, whose agents are
stand-ins, cannot.

| Stage | What a case is | What is scored |
| --- | --- | --- |
| Diagnosis | The fixture service broken on purpose, on the implementation side, the tests side or both, and its contract tests run against it. | Whether it blames the side that is really wrong; when that is the tests, whether it names exactly the wrong tests. |
| Routing | A change's brief over the fixture repository, with the route each criterion should get. | Whether each criterion gets an acceptable route, and how many it wrongly sends back to the user. |

## Layout

- `fixtures/rooms/`: a small FastAPI service for booking rooms by the hour, laid out as
  a repository the pipeline works on: `src/`, `Dockerfile`, `contract-tests/` and
  `contracts/` (requirements and API design; `openapi.yaml` is rendered from `api.json`
  when a case is built). All of its contract tests pass.
- `cases/diagnosis.json`: each case's `mutations` (exact text replacements in the
  fixture), the tests that must then fail (`failing`), the right verdict (`expected`) and
  words its instructions should contain (`mentions`). A case may add a change's `brief`.
- `cases/routing.json`: each case's brief (`requirements`) and, for each criterion, its
  `expected` route, the `acceptable` routes when a careful reader could defend more than
  one, and the files that meet an `already_met` criterion (`evidence`).
- `diagnosis.py`, `routing.py`: how a case becomes a session and a context, and the
  scorers.
- `fixtures.py`: builds the fixture checkouts and runs their contract tests (locally,
  without Docker) for the failed verification run a diagnosis reads.

Labels hold by construction. `python -m evals check` (and `tests/test_evals.py`) builds
every case without an agent and fails when the fixture fails its own tests, when a
mutation no longer applies, or when a diagnosis case does not fail exactly its `failing`
tests.

## Running

The evals run the agents as a worker does: they need Docker, the application database
(for the stages' model settings and the OpenAI endpoint) and the models' credentials, as
the sandbox worker has them. From `backend/`, with the dev stack's Postgres up:

```sh
python -m evals check                        # fixtures and labels only, seconds
python -m evals run diagnosis                # every case, with each stage's saved model
python -m evals run routing --case partly-met --keep
python -m evals run diagnosis --model pi:openai-codex/gpt-6.1-sol --name "gpt-6.1 baseline"
python -m evals run diagnosis --local        # nothing sent to Langfuse
```

- `--model adapter:model` (with `--thinking`) runs every agent with that model instead of
  the saved settings, to compare models on the same cases.
- `--concurrency` (default 2): each agent takes up to 4 GB and two CPUs.
- `--keep` leaves each session under `data/generated/eval-<stage>-<case>-<id>/`, with the
  agent's log and output.

With Langfuse configured (`LANGFUSE_*`, as for tracing), a run first syncs the cases into
the dataset `evals/<stage>` (items `<stage>-<case>`; items whose case was removed are
archived) and runs as an experiment over it: per-item scores on each item's trace, with
the agent's own trace nested under it, and the run's summary scores on the run. Compare
runs under Datasets → `evals/<stage>`. Every run also writes its results to
`data/evals/<stage>-<time>.json` and prints them.

## Scores

Diagnosis, per case:

- `verdict_valid`: it gave a verdict the host accepts.
- `target_correct`: it blamed the side that is wrong.
- `broken_tests_f1`: when the tests are wrong and it said so, how well the tests it named
  match the wrong ones. A repair may change only the tests named, so a missed test stays
  broken and an extra one may be "fixed" into asserting a bug.
- `instructions_grounded`: the share of the case's `mentions` its summary and instructions
  contain, a cheap check that the repair is told what to fix.

Per run: `accuracy`, `accuracy_implementation` and `accuracy_tests` (so a stage that
always blames one side cannot look good), `validity` and the mean `broken_tests_f1`.

Routing, per case:

- `routing_valid`: it routed the brief, past the host's checks of the component contract
  it wrote. A routing those checks reject fails a delivery as surely as a wrong route.
- `route_accuracy`: the share of the brief's criteria given an acceptable route.
- `wrong_stops`: criteria wrongly routed `unobservable` or `already_met`. Each one stops
  a delivery and asks the user to rephrase a criterion that was fine.
- `evidence_cited`: of the criteria rightly found already met, the share whose evidence
  names the code that meets them.

Per run: `accuracy` over all criteria, with the expected → chosen matrix in its comment,
`recall_<route>` for each expected route and `validity`.

## Adding cases

The most useful cases come from real failures: a diagnosis that blamed the wrong side, a
criterion routed `unobservable` that a test could prove. Reproduce its cause on the
fixture, or add a fixture beside `rooms` when it needs another kind of repository, add
the case, and run `python -m evals check`.

- A diagnosis case's mutations must be unique text in their files; list every test that
  then fails in `failing`, and for a case against the tests, the wrong ones in
  `expected.tests`. When both sides are broken, the right target is the side that causes
  most failures, as the stage's prompt says.
- A routing case's `expected` names every criterion of its brief. Give `acceptable` only
  where the stage's prompt really allows either reading; it is what keeps the score
  honest.
