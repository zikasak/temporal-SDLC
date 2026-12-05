# Plan: the repository's unit tests on the test side

Written on 2026-12-05. It assumes you know `plans/task-kinds-handover.md` and
`plans/component-contracts.md`.

## 1. The problem

Rule 4 of the handover: "The implementation agent must never see tests, and the test agent
must never see the implementation. This independence is the core of the design and holds
for every task kind."

Commit `7f3b8fb` ("Wait out provider limits…", 2026-11-13) added `.sdlc/checks.sh` and,
with it, gave every implementation author working in a checkout the repository's own unit
tests to read, run and change. Nothing in `plans/` records that decision. Today:

| Where | What breaks rule 4 |
|---|---|
| `implementation/activities.py` `prepare_inputs` | `unit_tests = bool(checkout) and not onboarding`: the repository's test directories and test files are copied into the author's workspace |
| `implementation/agent.py` `UNIT_TESTS_PROMPT` | the author reads the tests its change concerns, updates them, runs them |
| `implementation/agent.py` `MAINTENANCE_TESTS_PROMPT` | a maintenance author's brief "may be about" the tests; it adds and changes them |
| `implementation/agent.py` `CHECKS_REPAIR_PROMPT` | "First run the failed tests on their own and see them fail… or a test of the repository when your change rightly altered what it asserts" |
| `implementation/activities.py` `has_unit_tests`, `published_files`; `temporal/activities.py` `publish_repository_from` | the tests the implementation author changed are pushed |
| `verification/checks.py` `ANALYSIS_PROMPT`, `FINDINGS_PROMPT` | "The agent that fixes the checks may change the code and the repository's own unit tests" |
| `review/activities.py` (maintenance) | the review compares the tests the implementation author changed |
| `docs/service-implementation.md` | documents all of the above |

Only the onboarding author is already separated (and, since 2026-12-05, without the test
files beside the code either).

The reason the feature exists is real: once the checks script runs the repository's own
unit tests, a change that rightly alters what an old unit test asserts breaks that test,
and some author has to change it. That author must be on the test side.

## 2. Decisions (from the user)

1. The repository's own unit tests get an author of their own on the test side: the
   **unit test author**.
2. A maintenance task whose brief is about the tests goes to the test side, for now.
3. Unit stubs are made mechanically (3.2, A).
4. Test maintenance stays the kind `maintenance`; the interview records whether its brief
   is about the tests (3.6).
5. The unit test author sees a fixed list of build and test configuration per toolchain,
   for now (3.3).

## 3. The design

### 3.1 The invariant, restated

- The implementation author never sees a test: not the contract tests, component tests or
  browser tests (as today), and not the repository's unit tests (test directories and
  test files beside the code, `is_service_file` without `unit_tests`). It never changes
  or publishes one.
- The unit test author never sees the implementation's sources. It sees the repository's
  unit tests, the build and test configuration they need, the contract, and **stubs of the
  code its tests use**: the seams.
- What crosses between them is only failure output (test names, messages, the checks
  excerpt) and the diagnosis/analysis instructions, as `repair_request` already does.

### 3.2 Seams for unit tests

A unit test calls the code directly, so its author needs to know the signatures and
documented behaviour of what it calls. The component contracts already have the machinery:
stubs of existing symbols with signatures, types and behaviour docstrings but no bodies,
per language (`ComponentContract`: Java `.java` skeletons via `Stubs.java`, Python `.pyi`
via `make_stub`, TypeScript `.d.ts`), checked against the code by a trusted conformance
runner.

The unit test author is given **unit stubs**: stubs of every module its tests import from
the repository's sources (for a repair, those of the failed tests; for a maintenance task,
those the brief names, and those the existing tests import).

How the stubs are made: **mechanically** (decision 3), by a trusted tool per language
that reads the code, with no LLM: Java from the compiled classes and their Javadoc,
TypeScript by declaration emit (`tsc --declaration --emitDeclarationOnly`, which keeps
JSDoc), Python by `stubgen --include-docstrings`. This is deterministic and cheap, bodies
can never leak, and behaviour is documented only as far as the code documents it. A
language or part without a tool gets no stubs: the author works from the tests and the
failure output alone.

Not chosen: stubs written by an agent with code access, as the routing agent writes
component stubs, then checked by the conformance runner (an LLM step and a second reader
of the code).

The tool runs on the verification queue (it needs the code and the part's toolchain, as
the checks do), over the assembled repository, before each run of the unit test author.

Unit stubs are inputs of one run, not a published contract: they are not committed under
`contracts/` and nothing holds the implementation to them.

### 3.3 The unit test author (new stage)

- `UnitTestsWorkflow` on its own task queue (`UNIT_TEST_GENERATION_TASK_QUEUE`), in
  `agent_workflows/worker.py` `STAGES`; `STAGE = 'unit_tests'`.
- Package `app/unit_tests/` (activities, agent, workflows), built like `test_generation/`
  on `run_stage`.
- Workspace `/workspace/repository/`:
  - every unit test file of the checkout (`is_unit_test_file`), as published by its last
    run or as the checkout holds them;
  - the build and test configuration of each part, from a fixed list per toolchain
    (decision 5), never a source file:
    - Maven: `pom.xml`, `.mvn/`, `mvnw`;
    - Node.js: `package.json`, the lock file (`package-lock.json`, `pnpm-lock.yaml`,
      `pnpm-workspace.yaml`, `yarn.lock`), `tsconfig*.json`, `vitest.config.*`,
      `jest.config.*`, `vite.config.*`, `.npmrc`;
    - Python: `pyproject.toml`, `requirements*.txt`, `setup.cfg`, `pytest.ini`,
      `tox.ini` (`conftest.py` is a test file and comes with the tests);
  - `.sdlc/checks.sh` (read-only), so it knows how the tests are run;
  - `/workspace/stubs/`: the unit stubs (3.2);
  - `/workspace/input.json`: requirements, API, architecture, the brief, and for a repair
    the failure output and instructions.
- It cannot run the tests (no sources). It may run what needs none: installing
  dependencies, linting, type-checking against the stubs where the toolchain allows
  (Python with mypy against `.pyi`, TypeScript against `.d.ts`). Verification's checks run
  is its feedback, through repair rounds.
- Output: the changed unit test files only (validated by `is_unit_test_file`); anything
  else is dropped. Published to the session's artifacts as `unit-tests/`.
- Prompts: one for a repair (checks failure), one for review findings, one for a
  maintenance brief. Never delete, skip or weaken a test only to make it pass; a test that
  fails because the code is wrong is reported, not changed.

### 3.4 The implementation author without tests

- `prepare_inputs`: `copy_service(..., unit_tests=False)` always; the has-unit-tests
  fallback copy goes.
- Prompts: `UNIT_TESTS_PROMPT` goes; `MAINTENANCE_PROMPT` loses its test half (tests are not
  its to read or change); `MAINTENANCE_TESTS_PROMPT` goes; `CHECKS_REPAIR_PROMPT` says the
  failed tests are not in its workspace, to fix the code from the output, and that a test
  asserting what its change rightly altered is the unit test author's.
- `has_unit_tests`, `is_unit_test_file` stay only as the unit test author's filters;
  `published_files` becomes plain `is_service_file`.

### 3.5 Who repairs a failed checks run

`analyze_checks_failure` gets a `target`: `implementation` (the code broke what a test
rightly asserts, or a build) or `unit_tests` (a unit test asserts what the change rightly
altered, or no longer compiles against a changed signature). `ANALYSIS_PROMPT` and
`FINDINGS_PROMPT` say which author may change what; `parse_analysis` and
`fallback_analysis` (default `implementation`) carry it.

`_repair_checks` (`delivery/flow/verification.py`) sends the repair to the author the
target names: `_implement_service(repair)` or `_write_unit_tests(repair)`. The round history
(`rounds.py`) is unchanged. `RepairRound.target` gains `unit_tests`.

For an onboarding nothing changes: the existing code is right, so failing existing tests
stay as they are and the checks script author notes them (its prompt already says so).

### 3.6 Maintenance about the tests

The kind stays `maintenance` (decision 4). Its brief records what it concerns:
`Brief.concerns`, one of `code` (refactoring, CI, build, dependencies), `tests` (the
repository's own tests) or `both`. The interviewer asks the user and records it with a
tool beside `set_task_kind` (`set_maintenance_concerns`), never inferring it (rule 3);
the maintenance interview prompt asks for it, and "Generate document" is refused until it
is recorded. `requirements/prompt.py`, `tools/requirements.py`, the requirements state and
the brief carry it to `TaskSpec.brief`.

`DeliveryWorkflow._maintain` by `concerns`:

- `code`: the implementation author on the brief (no tests, 3.4), then verification as
  today: the repository's contract tests, then the checks. Unit tests a refactoring broke
  (a renamed class) are fixed by the unit test author through 3.5.
- `tests`: only the unit test author, on the brief. The code is unchanged, so the contract
  tests are not run again; verification is the checks script. While it fails, repair
  rounds go to the unit test author alone; a test that fails because the code is wrong is
  reported per the brief, not changed to pass (today's `MAINTENANCE_TESTS_PROMPT` rule,
  moved to the unit test author). Publication pushes only unit test files.
- `both`: the implementation author on the brief first, then the unit test author on the
  brief with stubs of the changed code, then verification; checks failures are routed by
  3.5.

Review compares the code, the unit tests, or both, before and after.

### 3.7 Code review

`ReviewTarget` gains `unit_tests`; the review is given the unit tests' diff beside the
code's; findings about a unit test go to the unit test author (`review.py` correction
rounds, `review_request`).

### 3.8 Publication and checks assembly

- `publish_repository_from`: the implementation tree replaces service files only; the
  `unit-tests/` tree, when the delivery has one, replaces unit test files only
  (`is_unit_test_file`); tests no author touched stay as the repository holds them.
- `verification/checks.py` `assemble_repository`: the checkout, then the implementation
  tree, then the unit tests tree, then the contract suite.
- Mention/merge-conflict/CI fix rounds route a unit test fix the same way.

### 3.9 Progress, retry and UI

`DeliveryProgress.unit_tests`, `unit_tests_error`; `RetryStage` gains `unit_tests`;
`delivery/service.py` retry validation; `frontend/src/Delivery.tsx` shows the stage
("Unit tests") when it ran, its repairs, and its retry.

### 3.10 What does not change

Contract tests, component tests, browser tests, routing, bugfix red → green, diagnosis of
contract/component test failures (`target` stays `implementation` or `tests`).

No compatibility code for running deliveries (handover rule 2).

## 4. Steps

0. Done on 2026-12-05: the onboarding author gets no test files beside the code either;
   its prompts no longer ask it to run tests; JDK 25, pnpm and corepack in the agent image;
   JDK 25 in the Java component runners.
1. Unit stubs tool per language (3.2, if A), with tests on fixture repositories.
2. `app/unit_tests/` stage, worker, queue, image role (3.3).
3. Checks analysis target and `_repair_checks` routing (3.5).
4. Implementation author without tests (3.4); publication and checks assembly (3.8).
5. `Brief.concerns` through the maintenance interview, task flow and delivery (3.6).
6. Review target `unit_tests` (3.7).
7. Progress, retry, UI (3.9); docs (`service-implementation.md`, `onboarding.md`,
   `interaction-schema.md`).

Each step leaves the backend suite green; steps 3 and 4 land together so no checks failure
is left without an author.

Status on 2026-12-05: steps 1 to 7 are done. Where the code differs from this plan:

- The stub tool strips the sources themselves rather than reading compiled output: javac's
  tree API for Java (`UnitStubs.java`), the TypeScript parser of the agent image for
  JavaScript and TypeScript (`unit-stubs.mjs`) and Python's `ast` (`unit_stubs.py`), each
  replacing bodies and computed values in the source text, so documentation comments stay
  as written and no build or dependency install is needed. TypeScript bodies return
  `undefined as any`, so tests still type-check against them.
- Every source the tool can read is stubbed, not only the modules the tests import: the
  author finds what it needs with its search tools, and nothing depends on resolving
  imports per language.
- The stage runs with the test generation's model settings (role `test_generation`) and an
  agent image of its own (`AGENT_ROLE=unit_tests`).

## 5. Tests

- Workspace boundaries at `prepare_inputs` of both authors: the implementation workspace
  holds no unit test, the unit test workspace no source (extend the existing
  `test_implementation.py` fixtures; a matching one for the new stage).
- Checks analysis routing: a failure the analysis puts on `unit_tests` runs the unit test
  author, one on `implementation` the implementation author (delivery workflow test with
  fake stages, as `test_delivery_workflow.py` does).
- Publication: unit test files come from `unit-tests/` only, service files from the
  implementation only.
- Maintenance concerning `tests`: only the unit test author runs; the code is never
  published. Concerning `code`: only the implementation author runs. A maintenance brief
  without `concerns` cannot be finalized.

## 6. Open questions

None left: the answers of 2026-12-05 are decisions 3 to 5.
