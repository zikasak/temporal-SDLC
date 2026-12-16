"""A repository's surface descriptor, `.sdlc/surfaces.yaml`.

```yaml
surfaces:
  cli:                              # the surface's name
    kind: command                   # http, command; command when omitted
    description: The tool's command line.
    runner: .sdlc/runners/cli/Dockerfile    # Dockerfile of the runner image
    run: .sdlc/runners/cli/run-tests.sh     # writes JUnit XML to $REPORT_DIR
    tests_dir: tests/cli            # where the test author writes
    test_glob: "tests/cli/**/*.sh"  # a test file a complete suite has
    authoring: .sdlc/runners/cli/AUTHORING.md   # how to write a test for the runner
    contract_dir: contracts/cli     # optional
    list_command: ./list-tests.sh   # optional: prints the test identities, one a line
    generator:                      # http only, optional
      name: rust-axum
      args: ["--additional-properties", "packageName=service"]
    suite_language: python          # http only, optional
```
The descriptor names no framework: everything a platform needs to run a surface is a path.
"""

import re
from dataclasses import dataclass, field
from typing import Any

import yaml

from app.surfaces.registry import UnknownSurfaceKind, declared_kinds, get_kind

DESCRIPTOR_PATH = '.sdlc/surfaces.yaml'
MAX_DESCRIPTOR_BYTES = 256 * 1024
MAX_SURFACES = 20
NAME = re.compile(r'[a-z0-9][a-z0-9_-]{0,39}')
MAX_TEXT = 2000
# A runner image is built from a Dockerfile; a build script is not accepted.
DOCKERFILE = re.compile(r'(?:.*/)?(?:Dockerfile(?:\..*)?|.*\.Dockerfile)')


def is_dockerfile(path: str) -> bool:
    return bool(DOCKERFILE.fullmatch(path))

_KEYS = {'kind', 'description', 'runner', 'run', 'tests_dir', 'test_glob', 'authoring',
         'contract_dir', 'list_command', 'generator', 'suite_language'}
_HTTP_ONLY = {'generator', 'suite_language'}


class DescriptorError(ValueError):
    """The descriptor as a whole cannot be read."""


@dataclass(frozen=True)
class Generator:
    """An openapi-generator server generator an http surface names (FR-327)."""
    name: str
    args: tuple[str, ...] = ()


@dataclass(frozen=True)
class Surface:
    name: str
    kind: str
    description: str
    # Repository paths, relative to its root.
    runner: str
    run: str
    tests_dir: str
    test_glob: str
    authoring: str | None = None
    contract_dir: str | None = None
    list_command: str | None = None
    generator: Generator | None = None
    suite_language: str | None = None
    # The entry as the descriptor has it, which the runner digest covers.
    entry: dict[str, Any] = field(default_factory=dict, compare=False)

    @property
    def runner_dir(self) -> str:
        return self.runner.rpartition('/')[0]


@dataclass(frozen=True)
class Descriptor:
    surfaces: tuple[Surface, ...] = ()
    # Why each surface that was left out is invalid, by name; the rest still stand.
    problems: dict[str, str] = field(default_factory=dict, compare=False)

    def get(self, name: str) -> Surface | None:
        return next((item for item in self.surfaces if item.name == name), None)

    @property
    def has_http(self) -> bool:
        return has_http(self.surfaces)


def has_http(surfaces: tuple[Surface, ...] | list[Surface]) -> bool:
    """Whether a project declares an http surface, which decides whether it has an API
    to design, a contract route and a service to launch."""
    return any(item.kind == 'http' for item in surfaces)


def safe_path(value: Any, what: str) -> str:
    """A repository-relative path of the descriptor: never absolute, never leaving the
    repository, never holding a character a shell or a Docker COPY would read specially."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{what} must be a path.')
    path = value.strip()
    if len(path) > 300 or '\\' in path or ':' in path or '\x00' in path or path.startswith(('/', '-')):
        raise ValueError(f'{what} must be a path inside the repository.')
    parts = path.split('/')
    if any(part in ('', '..') for part in parts[:-1]) or parts[-1] in ('', '..'):
        raise ValueError(f'{what} must be a path inside the repository.')
    if parts[0] == '.' and len(parts) > 1:
        path = '/'.join(parts[1:])
    return path


def _text(value: Any, what: str, required: bool = False) -> str | None:
    if value is None:
        if required:
            raise ValueError(f'{what} is required.')
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{what} must be text.')
    if len(value) > MAX_TEXT:
        raise ValueError(f'{what} is longer than {MAX_TEXT} characters.')
    return value.strip()


def _generator(value: Any) -> Generator | None:
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) - {'name', 'args'}:
        raise ValueError('generator must hold a name and optional args.')
    name = _text(value.get('name'), 'generator.name', required=True)
    assert name is not None
    args = value.get('args') or []
    if (not isinstance(args, list) or len(args) > 50
            or not all(isinstance(item, str) and 0 < len(item) <= 500 for item in args)):
        raise ValueError('generator.args must be a list of text arguments.')
    return Generator(name=name, args=tuple(args))


def _surface(name: str, entry: Any) -> Surface:
    if not isinstance(entry, dict):
        raise ValueError('The surface must be a mapping.')
    unknown = sorted(str(key) for key in entry if key not in _KEYS)
    if unknown:
        raise ValueError(f'Unknown keys: {", ".join(unknown)}.')
    kind_name = str(entry.get('kind') or 'command').strip().lower()
    try:
        kind = get_kind(kind_name)
    except UnknownSurfaceKind as exc:
        raise ValueError(str(exc)) from None
    if kind not in declared_kinds():
        raise ValueError(f'A repository does not declare {kind.name} surfaces; they are '
                         f'found in its code.')
    if kind.name != 'http' and _HTTP_ONLY & set(entry):
        raise ValueError('generator and suite_language belong to an http surface.')
    description = _text(entry.get('description'), 'description', required=True)
    assert description is not None
    runner = safe_path(entry.get('runner'), 'runner')
    if not is_dockerfile(runner):
        raise ValueError(f'The runner {runner} is not a Dockerfile: runner images are built '
                         'from a Dockerfile (Dockerfile, Dockerfile.* or *.Dockerfile).')
    run = safe_path(entry.get('run'), 'run')
    tests_dir = safe_path(entry.get('tests_dir'), 'tests_dir')
    test_glob = _text(entry.get('test_glob'), 'test_glob', required=True)
    assert test_glob is not None
    if test_glob.startswith('/') or '..' in test_glob.split('/') or '\x00' in test_glob:
        raise ValueError('test_glob must be a glob inside the repository.')
    authoring = entry.get('authoring')
    contract = entry.get('contract_dir')
    suite_language = _text(entry.get('suite_language'), 'suite_language')
    return Surface(
        name=name, kind=kind.name, description=description, runner=runner, run=run,
        tests_dir=tests_dir, test_glob=test_glob,
        authoring=safe_path(authoring, 'authoring') if authoring is not None else None,
        contract_dir=safe_path(contract, 'contract_dir') if contract is not None else None,
        list_command=_text(entry.get('list_command'), 'list_command'),
        generator=_generator(entry.get('generator')),
        suite_language=suite_language.lower() if suite_language else None,
        entry={key: entry[key] for key in sorted(entry, key=str)})


def parse(text: str) -> Descriptor:
    """The surfaces `.sdlc/surfaces.yaml` declares. A surface that is invalid is left out
    and reported in `problems`; a descriptor that cannot be read at all raises
    DescriptorError."""
    if len(text.encode('utf-8', 'replace')) > MAX_DESCRIPTOR_BYTES:
        raise DescriptorError(f'{DESCRIPTOR_PATH} is larger than {MAX_DESCRIPTOR_BYTES // 1024} KB.')
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        raise DescriptorError(f'{DESCRIPTOR_PATH} is not valid YAML.') from None
    if data is None:
        return Descriptor()
    if not isinstance(data, dict) or set(data) - {'surfaces'}:
        raise DescriptorError(f'{DESCRIPTOR_PATH} must hold one top-level key, surfaces.')
    declared = data.get('surfaces')
    if declared is None:
        return Descriptor()
    if isinstance(declared, list):
        # A list of entries that each carry their name is read as a mapping.
        mapping: dict[Any, Any] = {}
        for item in declared:
            if not isinstance(item, dict) or 'name' not in item:
                raise DescriptorError('Each of the surfaces must have a name.')
            mapping[item['name']] = {key: value for key, value in item.items() if key != 'name'}
        declared = mapping
    if not isinstance(declared, dict):
        raise DescriptorError('surfaces must be a mapping of names to surfaces.')
    if len(declared) > MAX_SURFACES:
        raise DescriptorError(f'A repository may declare at most {MAX_SURFACES} surfaces.')
    surfaces: list[Surface] = []
    problems: dict[str, str] = {}
    for key, entry in declared.items():
        name = str(key)
        if not NAME.fullmatch(name):
            problems[name[:40]] = ('The name must be 1 to 40 lowercase letters, digits, '
                                   '_ and -.')
            continue
        try:
            surfaces.append(_surface(name, entry))
        except ValueError as exc:
            problems[name] = str(exc)
    return Descriptor(surfaces=tuple(surfaces), problems=problems)
