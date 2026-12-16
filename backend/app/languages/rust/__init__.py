"""Rust: a Cargo project served over HTTP by the framework its repository chooses, and
Cargo/nextest contract tests that exercise it over HTTP and write JUnit reports.

The registry names no server generator and no web framework: a repository that wants a
server generated names an openapi-generator generator in its `.sdlc/surfaces.yaml`
(app.surfaces). Component contracts are not offered for Rust yet.
"""

import re
from pathlib import Path

from app.languages import Implementation, Language, TestReports, TestSuite, register
from app.languages.static_checks import GITLEAKS

IMPLEMENTATION_INSTRUCTIONS = """The service is a Rust application built with Cargo.
Split it into a library crate and a thin binary: put the service's code in src/lib.rs (and
the modules it declares), with every item an external test crate needs public, and keep
src/main.rs to a few lines that start the library's server. Tests in another crate can then
import the public items; nothing in main.rs may be needed by them.
Declare the dependencies in Cargo.toml, commit Cargo.lock, and check the code with
cargo build and cargo check; never run the service's tests (a separate suite exists).
The Dockerfile builds in a multi-stage build with the Rust toolchain image, copies the release
binary into a slim runtime image, runs as a non-root user and serves HTTP on 0.0.0.0:8080."""

TEST_SUITE_INSTRUCTIONS = """The suite is a separate Cargo project (its own Cargo.toml, package
`contract-tests`) of integration tests that exercise the service over HTTP.
Write the tests as files tests/*.rs, each a test binary, with functions annotated #[test] or
#[tokio::test]. List every crate the tests use under [dev-dependencies] in Cargo.toml (the
template has reqwest with the blocking client and rustls, serde, serde_json and tokio).
Read SERVICE_BASE_URL inside the tests, never at compile time, so that the suite builds
without the service, and let a test fail when the service is unavailable.
Run the tests with cargo-nextest, which writes the JUnit report the verification reads.
Check the suite with cargo check --tests (or cargo nextest run --no-run) and fix failures;
the service is not available here."""

TEST_GLOB = "tests/**/*.rs"
# The attributes that make a function a test.
TEST_ATTRIBUTE = re.compile(
    r"#\[\s*(?:[\w:]+::)?(?:test|rstest|test_case)\b[^\]]*\]")
FUNCTION = re.compile(r"\b(?:pub\s+)?(?:async\s+)?(?:unsafe\s+)?fn\s+(\w+)")
RAW_STRING = re.compile(r'b?r(#*)"')


def _skip(text: str, index: int) -> int:
    """Where the comment, string or character literal that starts at `index` ends; `index`
    when none does."""
    if text.startswith('//', index):
        end = text.find('\n', index)
        return len(text) if end < 0 else end
    if text.startswith('/*', index):
        depth, position = 0, index
        while position < len(text):
            if text.startswith('/*', position):
                depth += 1
                position += 2
            elif text.startswith('*/', position):
                depth -= 1
                position += 2
                if not depth:
                    return position
            else:
                position += 1
        return len(text)
    raw = RAW_STRING.match(text, index)
    if raw and (index == 0 or not (text[index - 1].isalnum() or text[index - 1] == '_')):
        end = text.find('"' + raw.group(1), raw.end())
        return len(text) if end < 0 else end + 1 + len(raw.group(1))
    if text[index] == '"':
        position = index + 1
        while position < len(text) and text[position] != '"':
            position += 2 if text[position] == '\\' else 1
        return min(position + 1, len(text))
    if text[index] == "'":
        # A character literal, not a lifetime.
        literal = re.match(r"'(?:\\.[^']*|[^\\'])'", text[index:index + 12])
        if literal:
            return index + literal.end()
    return index


def _body_end(text: str, start: int) -> int | None:
    """Where the body of the function whose signature starts at `start` ends: the closing
    brace that matches the first one outside parentheses."""
    depth = parentheses = 0
    index = start
    while index < len(text):
        skipped = _skip(text, index)
        if skipped != index:
            index = skipped
            continue
        char = text[index]
        if char == '(':
            parentheses += 1
        elif char == ')':
            parentheses -= 1
        elif char == ';' and not depth and not parentheses:
            return None
        elif char == '{' and not parentheses:
            depth += 1
        elif char == '}' and not parentheses:
            depth -= 1
            if not depth:
                return index
        index += 1
    return None


def _test_cases(project: Path) -> dict[str, str]:
    """Every test function of the project's tests/*.rs by `file#function`: the file is a
    test binary and nextest reports a test by its binary and name. Its source is the
    function with its attributes, layout aside, so that a changed test can be told from an
    untouched one; a function of the same name in two modules shares an identity."""
    cases: dict[str, str] = {}
    for file in sorted(project.glob(TEST_GLOB)):
        if file.is_symlink() or not file.is_file():
            continue
        text = file.read_text(encoding='utf-8', errors='replace')
        owner = file.relative_to(project / 'tests').with_suffix('').parts[0]
        end = -1
        for attribute in TEST_ATTRIBUTE.finditer(text):
            if attribute.start() < end:
                continue
            found = FUNCTION.search(text, attribute.end())
            if found is None:
                continue
            last = _body_end(text, found.end())
            if last is None:
                continue
            end = last
            source = ' '.join(text[attribute.start():last + 1].split())
            case = f'{owner}#{found.group(1)}'
            cases[case] = f'{cases[case]} {source}' if case in cases else source
    return cases


def _case_id(class_name: str, name: str) -> str:
    # nextest reports `<package>::<binary>` as the class name of an integration test and
    # the function's path within the binary (`module::function`) as its name.
    return f"{class_name.rpartition('::')[2]}#{name.rpartition('::')[2]}"


RUST = register(Language(
    name='rust', label='Rust (Cargo)',
    # No generator is named here: a repository may name one in its descriptor.
    generator_args=None,
    build_dirs=('target', '.cargo', 'node_modules', 'dist', '__pycache__', '.venv', 'venv'),
    implementation=Implementation(
        instructions=IMPLEMENTATION_INSTRUCTIONS,
        contract_paths=('src',), test_dirs=('tests',),
    ),
    # cargo-nextest's JUnit report, as the test runner image configures it.
    test_reports=TestReports(directory='/tests/target/nextest/default', pattern='junit.xml'),
    test_suite=TestSuite(
        template=Path(__file__).parent / 'test_suite',
        instructions=TEST_SUITE_INSTRUCTIONS,
        published=('tests', 'Cargo.toml', 'Cargo.lock', 'README.md'),
        test_glob=TEST_GLOB, test_cases=_test_cases, case_id=_case_id,
        required=('Cargo.toml',),
        # cargo-nextest's TEST_RUN_FAILED, which run-tests.sh passes through.
        failed_exit_code=100,
    ),
    agent_dockerfile=Path(__file__).resolve().parents[2] / 'agent_workflows' / 'Dockerfile',
    static_checks=(GITLEAKS,),
    # Component contracts are not offered for Rust yet.
    component_contract=None, component_suite=None,
))
