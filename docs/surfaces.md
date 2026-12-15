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
    runner: .sdlc/runners/cli/Dockerfile   # runner Dockerfile or build script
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

The web client shows the approvals in the Settings page's *Surfaces* section and in a
delivery's flow panel; only the administrator sees Approve and Reject.

## Rust

`backend/app/languages/rust` registers Rust (`get_language("rust")`): `src/lib.rs` plus a thin
`main.rs`, a Cargo contract suite run by cargo-nextest (JUnit in
`target/nextest/default/junit.xml`), `tests/` as the test directory, `tests.rs` and
`*_tests.rs` as unit-test files. It has no registered server generator (`generator_args` is
`None`: no code is generated unless the repository's http surface names a generator) and no
component contract yet.
