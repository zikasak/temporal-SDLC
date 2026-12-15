"""Container-only author of a declared surface's tests. Its filesystem holds the surface's
tests (its tests_dir), and, to read only, its runner files, authoring instructions and
contract; never the code the tests are held to."""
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
SURFACE = Path('/workspace/surface.json')

PROMPT = """You write the tests of one surface of the project's Git repository, named by the
`repository` entry of the input. `/workspace/surface.json` describes the surface: its
`name`, `description`, `tests_dir` (the only directory you may write in), `test_glob` (the
pattern a test file of a complete suite matches), the paths of its runner files and of its
authoring instructions. You are on the test side: you never see the code the tests are held
to, and its author never sees the tests.

/workspace/repository holds, at their paths in the repository:
- the surface's existing tests, in its `tests_dir`, which are yours to change;
- its runner files (the Dockerfile or build script and the run script), its authoring
  instructions (`authoring`, usually AUTHORING.md) and its contract directory, to read only.
  The runner builds an image from the repository, runs the tests and writes JUnit XML to
  $REPORT_DIR: read the authoring instructions first and write each test the way they say,
  so that the run script finds it and reports it.
The `routes` entry of the input lists the acceptance criteria this surface proves, with
the reason each was routed to it; the `brief` and the requirements say what they mean.

Only files inside `tests_dir` are kept: any change to a runner file, the authoring
instructions or any other file is discarded. Never delete, skip or weaken a test only to
make it pass: a test has to assert what the requirements and the brief say the code does.
Every criterion of `routes` needs at least one test that fails for exactly the behaviour
the criterion describes. Locate files with list_files and search_files and read only the
relevant line ranges with read_file; change tests with targeted edits using edit_file, and
create a file with write_file only when a new one is needed. Follow the conventions of the
existing tests and of the authoring instructions. You cannot run the surface here;
verification runs it after you finish and sends you what fails.
"""

REPAIR_PROMPT = """
This is a repair run: the surface's tests failed against the changed code. The `repair`
entry of the input holds `instructions`, an analysis of the failure that puts it on the
tests, and the failed tests with what each failed with. Correct the tests that assert
something the contract does not say, or that are written wrong; leave every other test as
it is. When a failure shows the code doing something the contract does not allow, the test
is right: leave it and say so in your notes.
"""

REPRODUCE_PROMPT = """
This is a reproduction run: the tests that prove the bug were run against the code as the
repository holds it, and the `repair` entry of the input names those that passed or did not
run there. A regression test has to fail without the fix: rewrite those so that they fail
for the behaviour the criterion describes (and still pass once it is fixed). Change only
those tests.
"""

REVIEW_PROMPT = """
This is a correction run after a code review. The `repair.review` entry of the input holds
the `findings` about the surface's tests (each with its summary, the file it is about, when
it is about one, and why it was sent to you) and, when present, the user's `instructions`
about them, which take precedence over the findings. Correct each finding with targeted
edits; leave what works as it is. A finding marked `reported_again` was sent to you
before, and the review found it again after your correction: settle it this time.
"""


def task_prompt(inputs: dict) -> str:
    repair = inputs.get('repair')
    if isinstance(repair, dict):
        if 'review' in repair:
            return REVIEW_PROMPT
        return REPRODUCE_PROMPT if repair.get('reproduce') else REPAIR_PROMPT
    return ''


def validate_completion(root: Path) -> None:
    """Nothing to build; the host keeps the files of tests_dir and verification runs them."""


async def main() -> None:
    context = await run_sync(Path('/workspace/input.json').read_text)
    inputs = json.loads(context)
    language = json.loads(await run_sync(LANGUAGE.read_text))
    await run_agent(AgentProfile(
        root=ROOT, prompt=(PROMPT + task_prompt(inputs)
                           + (USER_ANSWERS_PROMPT if inputs.get(USER_ANSWERS_KEY) else '')),
        initial_messages=[context],
        max_turns_env='SURFACE_TESTS_MAX_TURNS', validate_completion=validate_completion,
        completion_message='Surface tests completed',
        exhaustion_message='Surface tests exceeded the tool-turn limit',
        contracts=CONTRACTS if await run_sync(CONTRACTS.is_dir) else None,
        build_dirs=language['build_dirs'],
    ))


if __name__ == '__main__':
    configure_container_logging()
    asyncio.run(main())
