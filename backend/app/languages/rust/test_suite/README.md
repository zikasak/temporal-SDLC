# Service contract tests

This standalone Cargo project tests the service over HTTP using requirements and the
public API contract. It needs a Rust toolchain and `cargo-nextest`, or its built Docker image.

Start the implemented service and wait until it is ready, then run:

```sh
SERVICE_BASE_URL=http://localhost:8080 cargo nextest run
```

`SERVICE_BASE_URL` is required and must point at the running service. Supply credentials
through environment variables when the API requires authentication; document their names
here when adding those tests. Tests must fail when the service is unavailable.

Build the tests without contacting the service:

```sh
cargo nextest run --no-run
```

The tests are integration tests under `tests/*.rs`, each file a test binary, with the test
crate's dependencies under `[dev-dependencies]`. The Docker runner builds the suite while
its image is built and executes it when started:

```sh
docker run --rm --network service-tests -e SERVICE_BASE_URL=http://service:8080 TEST_IMAGE_ID
```

The verification worker starts both images on one network after generation succeeds,
supplies `SERVICE_WAIT_HOST=service` and `SERVICE_WAIT_PORT=8080`, and waits up to two
minutes for TCP readiness. The JUnit report is written to
`/tests/target/nextest/default/junit.xml` and collected by the verification worker along
with bounded container logs.
