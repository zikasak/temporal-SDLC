"""The tool the onboarding LLM records the project's surfaces with.

Not part of the chat TOOLSETS: the onboarding's surface drafting builds it itself.
"""

import logging
from dataclasses import dataclass, field
from typing import Annotated

from langchain_core.tools import BaseTool, tool

from app.surfaces import drafting

logger = logging.getLogger(__name__)

GUIDANCE = (
    "\nA surface is something of the project that tests can observe. Detect the project's "
    "surfaces from its code: record an `http` surface ONLY when the project serves HTTP "
    "(a web server or API it starts and listens on); a command-line tool, terminal screen, "
    "desktop window or any other application is a `command` surface. Record each with "
    "propose_surface (calling it again with the same name replaces it), at most "
    f"{drafting.MAX_PROPOSED}. For a `command` surface you write its runner: a Dockerfile "
    "that builds the application and the test tooling, ends as a non-root USER, copies "
    "run-tests.sh and runs it as its CMD. The Dockerfile is saved as "
    ".sdlc/runners/<name>/Dockerfile and run-tests.sh beside it, but the image is built "
    "with the repository root as its context: every COPY source is a path from the "
    "repository root (COPY .sdlc/runners/<name>/run-tests.sh ..., COPY . ...). The image "
    "is built with network access but runs without any, so fetch every dependency and "
    "compile what can be compiled while it is built, and run offline (such as cargo "
    "--offline, or a dependency cache baked into the image). The tests live in "
    "tests/<name>/; mind the build tool's own conventions for that directory, and name the "
    "smoke test file to match them: Cargo, for one, builds tests/*.rs and tests/*/main.rs "
    "as integration tests, so `cargo test --test <name>` runs only tests/<name>/main.rs. "
    "Match the project's real entry point too: an integration test cannot `use` a "
    "binary-only crate (a src/main.rs and no src/lib.rs), so such a runner must drive the "
    "built binary instead. run-tests.sh drives "
    "the application however the "
    "repository's own tooling does and writes JUnit XML into $REPORT_DIR (/reports, which "
    "the Dockerfile makes writable for its user); an AUTHORING.md telling a test author how "
    "to write tests for this surface; and a smoke test, one or two test files for the "
    "tests directory that really pass against the code as it is. The platform builds the "
    "runner and runs the smoke test; a surface that fails is left out. Use only what the "
    "code shows and do not assume any language or framework."
)


@dataclass
class SurfacesContext:
    """The surfaces one drafting recorded."""

    proposals: dict[str, drafting.Proposal] = field(default_factory=dict)


def build(ctx: SurfacesContext) -> list[BaseTool]:
    @tool
    def propose_surface(
        name: Annotated[str, "Lowercase letters, digits, _ and -; at most 40 characters."],
        kind: Annotated[str, "`http` only if the project serves HTTP, else `command`."],
        description: Annotated[str, "One or two sentences on what the surface is."],
        dockerfile: Annotated[str, "A command surface's runner Dockerfile; empty for http."] = "",
        run_script: Annotated[str, "A command surface's run-tests.sh, which writes JUnit XML "
                                   "to $REPORT_DIR; empty for http."] = "",
        authoring: Annotated[str, "A command surface's AUTHORING.md; empty for http."] = "",
        tests: Annotated[dict[str, str] | None,
                         "A command surface's smoke test: file path within its tests "
                         "directory, relative to it (`main.rs`, not `tests/<name>/main.rs`), "
                         "to the file's text. Name the file as the build tool's test "
                         "conventions require."] = None,
        test_glob: Annotated[str, "Glob of the surface's test files, such as "
                                  "`tests/<name>/**/*.sh`."] = "",
    ) -> str:
        """Record, or replace, a surface of the project with the files of its runner."""
        proposal = drafting.Proposal(
            name=name.strip(), kind=kind.strip().lower(), description=description,
            dockerfile=dockerfile, run_script=run_script, authoring=authoring,
            tests=dict(tests or {}), test_glob=test_glob)
        try:
            drafting.check(proposal)
            if (name not in ctx.proposals and len(ctx.proposals) >= drafting.MAX_PROPOSED):
                raise ValueError(f'At most {drafting.MAX_PROPOSED} surfaces.')
            if proposal.kind == 'http' and any(
                    item.kind == 'http' and item.name != proposal.name
                    for item in ctx.proposals.values()):
                raise ValueError('A project has at most one http surface.')
        except ValueError as exc:
            return f'Surface not recorded: {exc}'
        ctx.proposals[proposal.name] = proposal
        return f'Surface {proposal.name} recorded.'

    return [propose_surface]
