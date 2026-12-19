# Surfaces and runner approval

A *surface* is something of a project that tests can observe: its HTTP API, a seam of its
code, a page of its web client or, for any other application, whatever a repository's own
runner can drive. `backend/app/surfaces/` holds the registry of surface kinds
(`registry.py`: `component`, `browser`, `http` and the generic `command`), the parser of
the repository's descriptor (`descriptor.py`), the runner digest and its diff
(`digest.py`), the JUnit reader (`junit.py`) and the administrator's approvals
(`approvals.py`, `service.py`).

## `.sdlc/surfaces.yaml`

```yaml
surfaces:
  cli:
    kind: command                 # http or command (the default)
    description: The tool's command line.
    runner: .sdlc/runners/cli/Dockerfile   # runner Dockerfile (a build script is not accepted)
    run: .sdlc/runners/cli/run-tests.sh    # writes JUnit XML to $REPORT_DIR
    tests_dir: tests/cli
    test_glob: "tests/cli/**/*.sh"
    authoring: .sdlc/runners/cli/AUTHORING.md   # optional
    contract_dir: contracts/cli                 # optional
    list_command: ./list-tests.sh               # optional
  api:
    kind: http
    description: The HTTP API.
    runner: .sdlc/runners/api/Dockerfile
    run: .sdlc/runners/api/run-tests.sh
    tests_dir: tests/http
    test_glob: "tests/http/**/*.rs"
    generator: {name: rust-axum, args: []}      # optional server generator
    suite_language: python                      # optional
```

A project declares an `http` surface only when it serves HTTP: only then does it have an API
to design, a contract route and a service to launch. `component` and `browser` surfaces are
found in the code, not declared. A surface that is not valid is left out and reported; the
others stand. Paths are repository-relative and never leave the repository.

## Approval

The digest of a surface is the SHA-256 over its descriptor entry, its runner file, its run
script and every file they name, in a fixed order. Any change gives another digest, so the
earlier approval no longer applies; the other surfaces keep theirs.

* `GET /surfaces` lists every recorded digest (pending, approved, rejected) to any signed-in
  user, with the diff of the runner files against the last approved version.
* `PUT /surfaces/{owner}/{repo}/{surface}/digests/{digest}/decision` is the administrator's
  decision; anyone else gets 403. It may replace an earlier decision while the digest is the
  surface's current one (409 afterwards). A rejection tells the repository by a comment on
  the pull request that introduced the runner files or else by an issue; a missing
  permission is recorded as `permission_missing` and the rejection stands.
* A delivery runs the activity `runner_changes` before it verifies. When its branch changes
  a surface's runner code it records the branch digest, shows it in `runner_approvals`, and
  waits (`verification_status` `waiting`, flagged as waiting for the user) until the
  administrator has decided on each (`runner_decided` signal). A rejection cancels the
  delivery, and its task flow closes as cancelled. The workflow code is behind the
  `surface-runner-approval` patch.

* A delivery's runner files are the base branch's; its own branch's are used only when the
  digest of the files that would run is approved (`select_surfaces` in
  `surfaces/activities.py`). The digest also covers every file under a directory the
  Dockerfile or run script names (`COPY tests/cli /t`, `COPY . .`), bounded: past
  `MAX_FILES` the remaining files are covered by one hash entry, so a change still changes
  the digest.
* A decision applies to the digest wherever it was seen: every delivery waiting on it gets
  the `runner_decided` signal, and a rejection is announced on each one's pull request.

## Routing and verification

The routing prompt, the allowed routes and the route checks come from the registry
(`registry.route_names`, `describe_routes`, `kind_name_of`), not from route literals. The
routing is offered the `command` route only for the base branch's declared surfaces whose
current digest is approved (`routing.activities.offered_surfaces`), a `contract` route only
unless the descriptor declares surfaces without an http one, and the `component` and
`browser` routes as before; `unobservable` and `already_met` are always there. A `command`
route names its `surface`.

Verification runs each surface the criteria were routed to through its runner
(`verify_surfaces` activity, `surfaces/runner.py`): the runner Dockerfile is built with the
candidate tree as context, the image runs its run script as its command with `REPORT_DIR`
(`/reports`) set, in the usual confinement and without a network (an http surface gets the
service on its own network as `service:8080`, `SERVICE_BASE_URL`), and the JUnit XML it
wrote is read with `junit.parse_directory`. The HTTP service/runner pair is started only for
an http surface; a project without one routes nothing to `contract`.

## Onboarding

For a full onboarding the LLM detects the surfaces (`draft_onboarding_surfaces`, tool
`propose_surface`), and `surfaces/drafting.py` turns them into `.sdlc/surfaces.yaml`, each
command surface's runner Dockerfile, `run-tests.sh`, `AUTHORING.md` and smoke test. A runner
is built with the repository root as its context, so its Dockerfile copies
`.sdlc/runners/<name>/run-tests.sh` by that path (a proposal that does not is refused), and
it runs without a network, so it fetches its dependencies while it is built. The http
surface's `test_glob` is the language suite's glob under `contract-tests/`. The contract
is drafted before the surfaces are known: the drafting LLM records an API only for code
that serves HTTP, and once no http surface was detected its later turns get no API tools
but `set_language`. Before
the delivery starts, `smoke_test_surfaces` builds and runs each one in the sandbox without
waiting for approval; one that fails or writes no JUnit XML is excluded from the files and
reported in the session's `surfaces`. Without an http surface the session has no API
problems to fix, and its delivery writes no service, HTTP contract tests, root Dockerfile,
`api.json` or `openapi.yaml`: the drafted surfaces are what is verified, and their files are
published with the contract.

The web client shows the approvals in the Settings page's *Surfaces* section and in a
delivery's flow panel; only the administrator sees Approve and Reject.

## Rust

`backend/app/languages/rust` registers Rust (`get_language("rust")`): `src/lib.rs` plus a thin
`main.rs`, a Cargo contract suite run by cargo-nextest (JUnit in
`target/nextest/default/junit.xml`), `tests/` as the test directory, `tests.rs` and
`*_tests.rs` as unit-test files. It has no registered server generator (`generator_args` is
`None`: no code is generated unless the repository's http surface names a generator) and no
component contract yet.
