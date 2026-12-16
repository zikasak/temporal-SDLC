FROM rust:1-slim
RUN apt-get update && apt-get install -y --no-install-recommends pkg-config libssl-dev ca-certificates \
    && rm -rf /var/lib/apt/lists/*
# cargo-nextest runs the tests and writes their JUnit report.
RUN cargo install cargo-nextest --locked
RUN useradd --create-home --uid 10001 tester && mkdir /tests && chown tester:tester /tests
WORKDIR /tests
COPY --chown=tester:tester . .
# The nextest profile is the runner's own, written after the suite was copied: the JUnit
# report is always where the verification worker reads it.
RUN mkdir -p .config && printf '[profile.default.junit]\npath = "junit.xml"\n' > .config/nextest.toml \
    && chown -R tester:tester .config
USER tester
ENV CARGO_HOME=/home/tester/.cargo
# Dependencies are fetched and the tests compiled while the image is built, which is the
# only time the network is used: the tests run offline.
RUN cargo nextest run --no-run
ENV CARGO_NET_OFFLINE=true
ENTRYPOINT ["bash", "/tests/run-tests.sh"]
CMD ["cargo", "nextest", "run", "--offline", "--no-fail-fast"]
