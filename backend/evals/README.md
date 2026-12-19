# Evals

Evals of the pipeline's LLM stages: cases with known right answers, run through the
stage's production code path (`run_diagnosis`, `run_routing`) and scored. They answer
"is this model or prompt good at this stage?", which the unit tests, whose agents are
stand-ins, cannot.

| Stage | What a case is | What is scored |
| --- | --- | --- |
| Diagnosis | The fixture service broken on purpose, on the implementation side, the tests side or both, and its contract tests run against it. | Whether it blames the side that is really wrong; when that is the tests, whether it names exactly the wrong ones; whether its instructions cover every defect to repair. |
| Routing | A change's brief over the fixture repository, with the route each criterion should get. | Whether each criterion gets an acceptable route, and how many it wrongly sends back to the user. |

## Layout

- `fixtures/rooms/`: a small FastAPI service for booking rooms by the hour, laid out as
  a repository the pipeline works on: `src/`, `Dockerfile`, `contract-tests/` and
  `contracts/` (requirements and API design; `openapi.yaml` is rendered from `api.json`
  when a case is built). All of its contract tests pass.
- `cases/diagnosis.json`: each case's `mutations` (exact text replacements in the
  fixture, or text `append`ed to a file), the tests that must then fail (`failing`), the
  right verdict (`expected`) and, for each defect on the wrong side, a pattern its
  instructions must match to speak of it (`covers`). A case may add what a delivery's
  context may hold: a change's `brief`, `onboarding` or `review_findings`.
- `cases/routing.json`: each case's brief (`requirements`), `mutations` if its repository
  differs from the fixture, and, for each criterion, its `expected` route, the
  `acceptable` routes when a careful reader could defend more than one, and the code that
  meets an `already_met` criterion (`evidence`, from a `start` text to an `end` text).
- `cases/probes/<case>.py`: a contract test for each `contract` and `already_met`
  criterion of a routing case, which proves its label: the first must fail against the
  case's service as it is, the second pass.
- `diagnosis.py`, `routing.py`: how a case becomes a session and a context, and the
  scorers; `scoring.py`: what they share.
- `fixtures.py`: builds the fixture checkouts and runs their contract tests (locally,
  without Docker) for the failed verification run a diagnosis reads.

Every case has a `pattern`, the kind of judgement it asks for, and a run is summarised by
pattern as well. `one-line` cases are a floor that even small models clear; many of the
others pair look-alikes whose answers differ (the same failure with and without a review
finding that asked for it, a requirement the contract states and the code does not keep).
When the cases were written (December 2026), Opus 5.5 passed every one of them. Haiku 4.5
failed the diagnosis only on some runs of the `many` cases, and the routing on a few runs:
the cases tell those two apart, the diagnosis barely, and not two strong models.

Labels hold by construction. `python -m evals check` (and `tests/test_evals.py`) builds
every case without an agent and fails when the fixture fails its own tests, when a
mutation no longer applies, when a diagnosis case does not fail exactly its `failing`
tests, when a probe contradicts its label, or when the agent's workspace names the case or
a path of this host. The last matters because a case's id tells its label: an agent is
only ever given a session ID shaped like a delivery's, and the logs of the failed run have
the paths of the verification's containers. The `component` and `unobservable` labels have no such proof:
they rest on reading the stage's prompt.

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
python -m evals run diagnosis --repeat 3     # how often each case passes
```

- `--model adapter:model` (with `--thinking`) runs every agent with that model instead of
  the saved settings, to compare models on the same cases.
- `--concurrency` (default 2): each agent takes up to 4 GB and two CPUs.
- `--repeat N` runs each case N times. One answer says little about a case: compare models
  or prompts on at least three.
- `--keep` leaves each session under `data/generated/<session ID>/`, with the agent's log
  and output; the results say which case each session was.

A case that could not run (Docker, credentials, a provider's limit) is no wrong answer: it
is left out of every score, counted by `completed`, and makes the command exit with 1. An
agent stopped by its time limit is counted so too: read why before running it again.

With Langfuse configured (`LANGFUSE_*`, as for tracing), a run first syncs the cases into
the dataset `evals/<stage>` (items `<stage>-<case>`; items whose case was removed are
archived) and runs as an experiment over it: per-item scores on each item's trace, with
the agent's own trace nested under it, and the run's summary scores on the run. Compare
runs under Datasets → `evals/<stage>`. With `--repeat`, each repetition is an experiment of
its own. Every run also writes its results, with the model it used, to
`data/evals/<stage>-<time>.json` and prints them; each output is appended to
`data/evals/<stage>-outputs.jsonl` as soon as it is there, so a run that is stopped does not
lose what it finished.

## Scores

Read `pass_rate` first: the share of runs right in every respect (`passed`), since a right
verdict with the wrong tests named, or one wrong route among right ones, still fails a
delivery. Then per run, for both stages: `pass_rate_<pattern>`; with `--repeat`,
`unstable`, the share of cases that both passed and failed; and `completed`.

Diagnosis, per case:

- `verdict_valid`: it gave a verdict the host accepts.
- `target_correct`: it blamed the side that is wrong.
- `broken_tests_f1`: when the tests are wrong, how well the tests it named match the wrong
  ones; 0 when it blamed the service. A repair may change only the tests named, so a
  missed test stays broken and an extra one may be "fixed" into asserting a bug.
- `defects_covered`: when it blamed the right side, the share of that side's defects its
  `instructions` speak of. The repair is told nothing else, so its `summary` does not
  count, nor does repeating the failing tests' names. It is a check that a defect is
  mentioned, not that it is explained well.

Per run: `accuracy`, `accuracy_implementation` and `accuracy_tests` (so a stage that
always blames one side cannot look good), `validity`, and the means of `broken_tests_f1`
and `defects_covered`.

Routing, per case:

- `routing_valid`: it routed the brief, past the host's checks of the component contract
  it wrote. A routing those checks reject fails a delivery as surely as a wrong route.
- `route_accuracy`: the share of the brief's criteria given an acceptable route.
- `wrong_stops`: criteria wrongly routed `unobservable` or `already_met`. Each one stops
  a delivery and asks the user to rephrase a criterion that was fine.
- `evidence_cited`: of the criteria rightly found already met, the share whose evidence
  points at lines that meet them; a file without lines does not count. It is no part of
  `passed`: the user is shown it, and nothing else depends on it.

Per run: `accuracy` over all criteria, with the expected → chosen matrix in its comment,
`recall_<route>` for each expected route, `wrong_stop_rate`, `validity` and
`evidence_cited`.

## Adding cases

The most useful cases come from real failures: a diagnosis that blamed the wrong side, a
criterion routed `unobservable` that a test could prove. Reproduce its cause on the
fixture, or add a fixture beside `rooms` when it needs another kind of repository, add
the case, and run `python -m evals check`.

- A label must follow from the stage's prompt. Where two careful readers of the prompt
  could disagree, the case measures taste: leave it out.
- A diagnosis case's mutations must be unique text in their files; list every test that
  then fails in `failing`, and for a case against the tests, the wrong ones in
  `expected.tests`. When both sides are broken, the right target is the side that causes
  most failures, as the stage's prompt says.
- A routing case's `expected` names every criterion of its brief. Give `acceptable` only
  where the stage's prompt really allows either reading; it is what keeps the score
  honest.
- Run the new case a few times and read what fails before trusting it: a strong model that
  fails it every time, for the same reason, has usually found a wrong label.

Not covered yet: diagnoses of changes with component or browser tests, routing in a
repository with a web client (`browser` routes), declared surfaces (`command` routes), and
languages other than Python.
