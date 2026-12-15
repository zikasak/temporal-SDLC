"""Where a session's files are on the worker's disk.

Each session has one directory, `<GENERATED_CODE_DIR>/<session_id>/`:

    repository/              the Git working copy of the session's repository
    implementation/service/  the service its author wrote, without any test
    unit-tests/files/        the repository's own unit tests, as their author left them
    surfaces/files/          the surface files an onboarding drafted
    surface-tests/<name>/files/  the tests of a declared surface, as its author left them
    tests/suite/             the contract tests their author wrote
    component-tests/suite/   the component tests, per part of the repository
    documentation/files/     the documentation its author changed

The stages write these; publication reads them into `repository/` and pushes it.
"""

from dataclasses import dataclass
from pathlib import Path

from app.github.checkout import CHECKOUT_DIR, checkout_path
from app.verification.models import COMPONENT_TESTS_ARTIFACT


@dataclass(frozen=True)
class SessionWorkspace:
    root: Path

    @classmethod
    def of(cls, generated_code_dir: Path, session_id: str) -> 'SessionWorkspace':
        """The workspace of `session_id`; an invalid ID raises CheckoutError."""
        return cls(checkout_path(generated_code_dir, session_id).parent)

    @property
    def checkout(self) -> Path:
        return self.root / CHECKOUT_DIR

    @property
    def service(self) -> Path:
        return self.root / 'implementation' / 'service'

    @property
    def unit_tests(self) -> Path:
        return self.root / 'unit-tests' / 'files'

    @property
    def suite(self) -> Path:
        return self.root / 'tests' / 'suite'

    @property
    def component_tests(self) -> Path:
        return self.root / COMPONENT_TESTS_ARTIFACT / 'suite'

    @property
    def documentation(self) -> Path:
        return self.root / 'documentation' / 'files'

    def surface_tests(self, name: str) -> Path:
        """The published tests of the declared surface `name`: its tests_dir's files."""
        return self.root / 'surface-tests' / name / 'files'

    @property
    def drafted_surfaces(self) -> Path:
        """The surface files an onboarding drafted (`.sdlc/surfaces.yaml`, the runners,
        AUTHORING.md and smoke tests), as the code review reads them before publication
        writes them into the repository."""
        return self.root / 'surfaces' / 'files'
