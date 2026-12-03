# Backend test suite audit

Scope: the backend's own tests under `backend/tests` (TR-19). The frontend's tests, the
component tests (`component-tests/`) and the contract tests are out of scope. No
production code was changed (TR-22). Every new or changed test runs in the existing
`Backend tests` step of `.github/workflows/ci.yml` and in `.sdlc/checks.sh` (TR-23).

## Method

- Mapped every module under `backend/app` to the test files that import it. Then read the
  modules no test imports, to tell which ones are covered indirectly through their routes
  or workflows (for example `app.review.settled` through the review rounds in
  `test_deterministic_checks.py`, or `app.temporal.deadline` through
  `test_chat_deadline.py`) and which hold logic that no test reaches.
- Looked for test functions without an `assert` or `pytest.raises`, and read each one.
- Looked for fixed `sleep` calls that decide what a test observes, which are tests
  whose result depends on timing.
- Judged each gap case by case. There is no coverage percentage target.

## Coverage gaps (fixed by adding tests)

| Backend component | Gap | Added |
|---|---|---|
| Skills (`app.skills.files`) | Nothing tested the Agent Skills reader the agents use: frontmatter validation, discovery of local skills that skips invalid ones (FR-293), a local skill hiding a global one of the same name (FR-289), the skill tools refusing paths outside the skill, symlinks and binary files (FR-285), the 64 KB cut, AGENTS.md read only from the root and truncated with a notice (FR-286, NFR-17), and the workspace snapshot round trip. | `test_skill_files.py` |
| Skills (`app.skills.uploads`) | Nothing tested global skill upload validation (FR-287, FR-292, NFR-16): a single SKILL.md or a .zip of one skill folder; rejection of archives without a SKILL.md, with several skill folders, with paths outside the folder (`..`, absolute, drive, backslash), with symlinks or too many files; rejection of non-UTF-8 and empty uploads; the 5 MB limit at its boundary. | `test_skill_uploads.py` |
| GitHub connector (`app.github.webhooks`) | No test sent a webhook delivery, so these were all untested: signature verification (FR-44, FR-49), including malformed signatures; whole-word, case-insensitive detection of `@app` mentions (FR-41); parsing of conversation and inline review comments and their threads (FR-45), including invalid payloads and URLs that point elsewhere; ignoring of edits, issues, the app's own comments and pull requests the app did not open (FR-42); and parsing of the `closed` and conflict-relevant `pull_request` events (FR-104, FR-216). | `test_github_webhooks.py` |
| Requirements (`app.requirements.lookup`) | Nothing tested the recognised forms of requirement IDs (FR-124), or which version of a requirement the lookup shows (FR-119, FR-265): the session's version over the existing one, retired ones marked, and fallbacks for a missing category or priority. | `test_requirements_lookup.py` |
| Review (`app.review.settled`) | The review-round tests cover the main path. The edges were untested: an unreadable, malformed or oversized `reviewed.json`; runs of the round in progress, which must not count for its other parts; a run resumed from its pending note, recorded once; the bound of `KEPT_RUNS`. | `test_review_settled.py` |

## Weak tests (strengthened)

| Backend component | Test | Weakness | Change |
|---|---|---|---|
| Routing (`app.routing.agent`) | `test_routing_seam_modules.py::test_agent_accepts_path_form_of_a_stub` | No assertion: it only called `validate_completion`. | It now also runs the final check, then the host's `check_seams` on the routes the agent wrote, and asserts that the seam is recorded under the stubbed module's dotted name (FR-198). |
| Routing (`app.routing.agent`) | `test_routing_seam_modules.py::test_final_check_leaves_unmatched_modules_to_check_seams` | No assertion. The comment claimed that `check_seams` then fails, but nothing checked it, and nothing showed that the running agent's check would have rejected the same routing. | It now asserts that `validate_completion` rejects the routing, that `validate_final` accepts it, and that `check_seams` fails with its exact message (FR-199, FR-200). |
| Orchestration worker (`app.docker_agents`) | `test_docker_logging.py::test_unavailable_container_logs_never_fail_the_observed_run` | No assertion. Its body was `pass`, so it neither showed that the observed run executes nor that the run's own errors still propagate. | It now asserts that the body runs, and that an exception raised by the observed run reaches the caller unchanged. |
| Agent runtime (`app.agent_workflows.runtime`) | `test_agent_workflows.py::test_cancelled_shell_stops_its_descendants`, `::test_shell_command_is_stopped_after_the_time_it_was_given`, `::test_shell_command_ends_what_it_left_running_in_the_background` | Timing-dependent. Each slept a fixed time (0.5 s, 1.5 s, 0.8 s), then checked that a file the child would write late did not exist. On a loaded machine, a child that was never stopped could still be starting up when the check ran, so the test would pass falsely. The fixed sleeps also cost time on every run. | Each test now takes the PID of the child process: from the child itself, or from `$!` for the background child. It then waits, with a 5 s deadline, until `/proc` shows the process has exited or is a zombie. If the process is reaped between opening its `/proc/<pid>/stat` file and reading it, the read raises `ProcessLookupError`, and the helper also counts that as exited. A process that is not stopped now fails the test instead of escaping it, and the tests no longer sleep a fixed time. |

## Reviewed and kept as they are

- `test_component_contract_docker.py::test_a_stub_generated_by_make_stub_conforms` has no
  `assert`, but `check_conformance`, the production check it calls, raises when the stub
  does not conform. Its sibling tests assert that it does.
- `test_requirements_workflow.py::test_answer_in_the_first_task_runs_one_turn` sleeps
  0.5 s so that the update is queued before a worker polls. Its assertions hold either
  way, so it is not flaky. Under heavy load it might not exercise the queued-update
  path, and no public Temporal client API can observe an admitted-but-unhandled update
  to wait on instead.
- `test_tracing.py` waits 1 s inside a model reply that is delayed by 20 s, so the margin
  is large and the test is not timing-sensitive in practice.
- Other modules that no test imports directly (`app.delivery.flow.*`,
  `app.onboarding.*`, `app.requirements_review.*`, `app.api.routes.*`) are exercised
  through the workflow and API tests (`test_delivery_workflow.py`, `pipeline.py`,
  `test_resilience.py` and others), and through the contract tests, which are not part of
  this audit.

## Production bugs exposed (not fixed; no test added)

1. **Skills: a skill file whose name contains `:` is listed but cannot be read**
   (`app/skills/files.py`, component Skills; FR-283). `skill_files()` lists every regular
   file, so `read_skill` names, for example, `notes:v2.md` as "readable with
   read_skill_file". But `_inside()` refuses any path that contains `:`, so
   `read_skill_file` answers "has no file 'notes:v2.md'". For the same reason,
   `write_snapshot` silently leaves the file out of the agent's workspace copy. The test
   that exposes it, which would fail today:

   ```python
   def test_every_listed_skill_file_is_readable(tmp_path):
       root = tmp_path / 'skill'
       root.mkdir()
       (root / 'SKILL.md').write_text('---\nname: x\ndescription: y\n---\nbody')
       (root / 'notes:v2.md').write_text('hello')
       skills = [files.Skill('x', 'y', root)]
       assert 'notes:v2.md' in files.read_text(skills, 'x')
       assert files.read_file_text(skills, 'x', 'notes:v2.md') == 'hello'  # fails
   ```

   The upload validation is inconsistent in the same way: `app/skills/uploads.py`
   rejects a top-level `notes:v2.md` in an archive as "outside the skill folder", but
   accepts `deploy/notes:v2.md`. The fix belongs in production code: either refuse to
   list such files, or allow `:` in names that are not drive-letter prefixes.

## Follow-ups not done here

- The frontend tests, and removing redundant or duplicate tests, were not in scope (open
  questions of the task).
