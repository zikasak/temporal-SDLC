"""Container-only author of the repository's own unit tests. Its filesystem holds those tests,
the build and test configuration and stubs of the sources; never the sources themselves."""
import asyncio
import json
from pathlib import Path

from app.asyncio_utils import run_sync
from app.agent_workflows.runtime import AgentProfile, configure_container_logging, run_agent
from app.llm.questions import USER_ANSWERS_KEY, USER_ANSWERS_PROMPT

ROOT = Path('/workspace/repository')
# Present only when the contracts were too large to embed in input.json.
CONTRACTS = Path('/workspace/contracts')
LANGUAGE = Path('/workspace/language.json')
CHECKS_SCRIPT = '.sdlc/checks.sh'

PROMPT = """You write the unit and integration tests of the project's Git repository, named by
the `repository` entry of the input: its own tests, in its test directories and the test
files beside its code (such as `src/test/java/`, `tests/`, `*.test.ts`, `test_*.py`). You
are on the test side: you never see the code the tests are held to, and its author never
sees the tests. /workspace/repository holds, at their paths in the repository:
- every unit test file and test support file, which are yours to change;
- the build and test configuration of each part (such as pom.xml, package.json, lock
  files, tsconfig, vitest, jest or pytest settings) and the checks script {checks},
  which builds every part and runs these tests as the repository's CI does;
- stubs of the sources: each source file with its declarations, signatures, types,
  annotations and documentation as the code has them, but every body and computed value
  replaced (Java bodies throw UnsupportedOperationException, TypeScript and JavaScript
  ones return undefined, Python ones are `...`). They say what the code offers and
  documents, never how it does it; do not guess at what a stub leaves out.
`sources_without_stubs` in the input lists source files that exist but have no stub
(resources, assets, or sources the stub tool could not read).
The supplied requirements and OpenAPI design are the contract the service is built to, and
the authority on what the code must do.

Only unit test files are kept: any change to a stub, a configuration file or the checks
script is discarded. Never delete, skip or weaken a test only to make it pass: a test has to
assert what the code rightly does, as the contract, the brief and the documented behaviour
of the stubs say. Locate tests with list_files and search_files and read only the relevant
line ranges with read_file; change them with targeted edits using edit_file, and create a
file with write_file only when a new one is needed. Follow the conventions of the existing
tests.

The stubs make the tests compile and type-check, so you may install dependencies and
compile or type-check them with the part's own tool, as the checks script does (such as
`mvn -q test-compile`, `tsc --noEmit` or mypy), and fix what does not compile. Do not run
the tests: every stub body fails, so they say nothing here. Verification runs the checks
script over the real code after you finish and sends you what fails.
"""

REPAIR_PROMPT = """
This is a repair run: the repository's checks script failed after a change to the code.
The `repair` entry of the input holds `instructions`, an analysis of the failure that puts
it on the tests, and `checks`, the relevant part of the script's output, which starts with
the tests that failed and what each failed with. Change the tests that assert what the
change rightly altered, or that no longer compile against a changed signature, so that
they assert what the code now rightly does; leave every other test as it is. When a
failure shows the code doing something the contract does not allow, the test is right:
leave it and say so in your notes.
"""

REVIEW_PROMPT = """
This is a correction run after a code review. The `repair.review` entry of the input holds
the `findings` about the unit tests (each with its summary, the file it is about, when it
is about one, and why it was sent to you) and, when present, the user's `instructions`
about them, which take precedence over the findings. Correct each finding with targeted
edits; leave what works as it is. A finding marked `reported_again` was sent to you
before, and the review found it again after your correction: settle it this time.
"""

BRIEF_PROMPT = """
The `brief` entry of the input is the task: a maintenance of the repository that concerns
its tests, saying what should change, how it should be afterwards and how to tell the
change is complete. The code, the service's API and its behaviour stay as they are; only
the tests change. When a test the brief asks for would fail because the code is wrong, and
the brief does not ask to report such cases elsewhere, do not add it; say so in your notes.
Only finish once the brief is met.
"""


def task_prompt(inputs: dict) -> str:
    repair = inputs.get('repair')
    if isinstance(repair, dict):
        return REVIEW_PROMPT if 'review' in repair else REPAIR_PROMPT
    return BRIEF_PROMPT if inputs.get('brief') else ''


def validate_completion(root: Path) -> None:
    """Nothing to build; the host keeps the unit test files and the checks judge them."""


async def main() -> None:
    context = await run_sync(Path('/workspace/input.json').read_text)
    inputs = json.loads(context)
    language = json.loads(await run_sync(LANGUAGE.read_text))
    await run_agent(AgentProfile(
        root=ROOT, prompt=(PROMPT.format(checks=CHECKS_SCRIPT) + task_prompt(inputs)
                           + (USER_ANSWERS_PROMPT if inputs.get(USER_ANSWERS_KEY) else '')),
        initial_messages=[context],
        max_turns_env='UNIT_TESTS_MAX_TURNS', validate_completion=validate_completion,
        completion_message='Unit tests completed',
        exhaustion_message='Unit tests exceeded the tool-turn limit',
        contracts=CONTRACTS if await run_sync(CONTRACTS.is_dir) else None,
        build_dirs=language['build_dirs'],
    ))


if __name__ == '__main__':
    configure_container_logging()
    asyncio.run(main())
