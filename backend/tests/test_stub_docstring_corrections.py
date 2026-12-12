"""The component tests' author corrects the docstrings of stubs the delivery added, for
review findings about them, and nothing else of the component contract."""
from pathlib import Path

import pytest

from app.github.checkout import CHECKOUT_DIR
from app.languages import get_language, get_part_language
from app.routing.parts import SERVICE_PART, ComponentPart
from app.test_generation.components import STUB_CORRECTIONS_DIR, stub_corrections

SERVICE = ComponentPart(SERVICE_PART, '.', get_language('python'))
FRONTEND = ComponentPart('frontend', 'frontend', get_part_language('typescript'))
PARTS = [SERVICE, FRONTEND]

PY_STUB = 'app/api/routes/settings.pyi'
PY = '''from typing import Any

def read_settings(user: dict) -> dict:
    """GET /settings answers provider_max_age_seconds."""
    ...
router: Any
'''
PY_DOC = PY.replace('answers provider_max_age_seconds',
                    'answers a stale flag per provider; ?refresh=true discovers again')

TS_STUB = 'src/Settings.d.ts'
TS = '''import type { JSX } from "react";

/**
 * The tab calls GET /api/settings/providers.
 */
declare function Settings(): JSX.Element;
export default Settings;
'''
TS_DOC = TS.replace('GET /api/settings/providers', 'GET /api/settings?refresh=true')


def _session(tmp_path: Path, published: dict[str, str] | None = None) -> Path:
    """A session whose routing kept PY and TS, with `published` stubs in its checkout."""
    session = tmp_path / 'session'
    for part, path, text in ((SERVICE, PY_STUB, PY), (FRONTEND, TS_STUB, TS)):
        stub = part.routed_contract(session) / path
        stub.parent.mkdir(parents=True)
        stub.write_text(text)
    for path, text in (published or {}).items():
        file = session / CHECKOUT_DIR / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)
    return session


def _output(tmp_path: Path, corrected: dict[str, str]) -> Path:
    output = tmp_path / 'output'
    for path, text in corrected.items():
        file = output / STUB_CORRECTIONS_DIR / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)
    return output


def test_corrected_docstrings_replace_the_routed_stubs_once_applied(tmp_path):
    session = _session(tmp_path)
    output = _output(tmp_path, {f'components/{PY_STUB}': PY_DOC,
                                f'parts/frontend/components/{TS_STUB}': TS_DOC})
    apply = stub_corrections(PARTS, session, True, output)
    assert apply is not None
    # Nothing changes before the suite is published.
    assert (SERVICE.routed_contract(session) / PY_STUB).read_text() == PY
    apply()
    assert (SERVICE.routed_contract(session) / PY_STUB).read_text() == PY_DOC
    assert (FRONTEND.routed_contract(session) / TS_STUB).read_text() == TS_DOC


def test_a_run_that_corrects_no_stub_changes_nothing(tmp_path):
    assert stub_corrections(PARTS, _session(tmp_path), True, tmp_path / 'output') is None


@pytest.mark.parametrize('corrected, allowed, error', [
    # A signature is the contract the tests and the code were checked against.
    ({f'components/{PY_STUB}': PY_DOC.replace('user: dict', 'user: dict, refresh: bool')},
     True, 'changes more than docstrings'),
    ({f'parts/frontend/components/{TS_STUB}': TS_DOC.replace('(): JSX', '(props: {}): JSX')},
     True, 'changes more than docstrings'),
    ({'components/app/new.pyi': PY}, True, 'corrects no stub'),
    ({'runtime.json': '{}'}, True, 'not a stub of a component contract'),
    # Only a correction of review findings may touch the stubs.
    ({f'components/{PY_STUB}': PY_DOC}, False, 'review findings'),
])
def test_anything_but_a_docstring_of_an_existing_stub_is_rejected(tmp_path, corrected,
                                                                   allowed, error):
    session = _session(tmp_path)
    with pytest.raises(RuntimeError, match=error):
        stub_corrections(PARTS, session, allowed, _output(tmp_path, corrected))
    assert (SERVICE.routed_contract(session) / PY_STUB).read_text() == PY


def test_a_docstring_the_repository_published_is_left_to_the_user(tmp_path):
    session = _session(tmp_path, {f'contracts/components/{PY_STUB}': PY})
    with pytest.raises(RuntimeError, match='published'):
        stub_corrections(PARTS, session, True,
                         _output(tmp_path, {f'components/{PY_STUB}': PY_DOC}))
