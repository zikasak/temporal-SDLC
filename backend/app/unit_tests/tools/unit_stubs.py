"""Trusted tool: stubs of a repository's sources for the author of its unit tests.

    python3 unit_stubs.py <repository> <report>

Run in the agent image without a network over a copy of the repository's source files
(never its tests). Each source file it can read becomes a stub at the same path: the
same declarations, signatures, types, annotations and documentation comments, with every
body and every computed value replaced, so the author of the unit tests learns what the
code offers and documents, never how it does it. Python is stubbed here; Java by
UnitStubs.java and JavaScript/TypeScript by unit-stubs.mjs beside this file. The report is
JSON: {"stubs": {path: text}, "skipped": [path, ...], "errors": [message, ...]}; a file or
language the tools cannot read is skipped, never copied as it is."""

import ast
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
PYTHON = ('.py',)
JAVA = ('.java',)
SCRIPT = ('.ts', '.tsx', '.mts', '.cts', '.js', '.jsx', '.mjs', '.cjs')
# The report must stay well below what the host reads back.
MAX_TOTAL_BYTES = 6 * 1024 * 1024
TOOL_TIMEOUT = 300
# Calls whose value is a declaration rather than a computation, kept as written.
DECLARING_CALLS = {'TypeVar', 'ParamSpec', 'TypeVarTuple', 'NewType', 'NamedTuple',
                   'namedtuple', 'TypedDict', 'field', 'Field', 'Enum', 'IntEnum', 'StrEnum',
                   'auto', 'Annotated', 'Literal', 'Optional', 'Union'}
STUB_BODY = '...'


def _declarative(node: ast.expr) -> bool:
    """A value kept in a stub: a literal, a name, or a declaring call of literals."""
    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, (ast.Name, ast.Attribute)):
        return True
    if isinstance(node, ast.UnaryOp) and isinstance(node.operand, ast.Constant):
        return True
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return all(_declarative(item) for item in node.elts)
    if isinstance(node, ast.Dict):
        return all(item is not None and _declarative(item) for item in node.keys) and all(
            _declarative(item) for item in node.values)
    if isinstance(node, ast.Subscript):
        return _declarative(node.value) and _declarative(node.slice)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        # A union type such as `int | None`.
        return _declarative(node.left) and _declarative(node.right)
    if isinstance(node, ast.Call):
        name = node.func.attr if isinstance(node.func, ast.Attribute) else (
            node.func.id if isinstance(node.func, ast.Name) else '')
        return name in DECLARING_CALLS and all(
            _declarative(item) for item in node.args) and all(
            _declarative(item.value) for item in node.keywords)
    return False


def _docstring(statement: ast.stmt) -> bool:
    return (isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant)
            and isinstance(statement.value.value, str))


def _type_checking(statement: ast.stmt) -> bool:
    test = statement.test if isinstance(statement, ast.If) else None
    return bool(test is not None and 'TYPE_CHECKING' in ast.unparse(test))


class _Edits:
    """Byte ranges of the source, by line and column as ast reports them, replaced."""

    def __init__(self, source: bytes) -> None:
        self.source = source
        self.starts = [0]
        for index, byte in enumerate(source):
            if byte == 0x0A:
                self.starts.append(index + 1)
        self.edits: list[tuple[int, int, bytes]] = []

    def offset(self, line: int, column: int) -> int:
        return self.starts[line - 1] + column

    def replace(self, first: ast.AST, last: ast.AST, text: str) -> None:
        self.edits.append((self.offset(first.lineno, first.col_offset),  # type: ignore[attr-defined]
                           self.offset(last.end_lineno, last.end_col_offset),  # type: ignore[attr-defined]
                           text.encode()))

    def apply(self) -> bytes:
        result = self.source
        for start, end, text in sorted(self.edits, reverse=True):
            result = result[:start] + text + result[end:]
        return result


def _stub_body(edits: _Edits, body: list[ast.stmt], scope: str) -> None:
    """Stub the statements of a module or class body in place."""
    for statement in body:
        if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
            kept = 1 if statement.body and _docstring(statement.body[0]) else 0
            rest = statement.body[kept:]
            if rest:
                edits.replace(rest[0], rest[-1], STUB_BODY)
            else:
                # Only a docstring: it stays the whole body.
                continue
        elif isinstance(statement, ast.ClassDef):
            _stub_body(edits, statement.body, 'class')
        elif isinstance(statement, (ast.Import, ast.ImportFrom)):
            continue
        elif isinstance(statement, (ast.Assign, ast.AnnAssign, ast.TypeAlias)):
            value = getattr(statement, 'value', None)
            if value is not None and not _declarative(value):
                edits.replace(value, value, STUB_BODY)
        elif _docstring(statement) or (scope == 'module' and _type_checking(statement)):
            continue
        else:
            # Anything the module or class does rather than declares.
            edits.replace(statement, statement, 'pass')


def stub_python(source: str) -> str:
    tree = ast.parse(source)
    edits = _Edits(source.encode())
    _stub_body(edits, tree.body, 'module')
    return edits.apply().decode()


def _run(command: list[str], files: list[str], output: Path) -> dict[str, str]:
    with tempfile.NamedTemporaryFile('w', suffix='.txt', delete=False) as listed:
        listed.write('\n'.join(files))
    try:
        subprocess.run([*command, listed.name, str(output)], check=True,
                       timeout=TOOL_TIMEOUT, stdout=sys.stderr)
        return json.loads(output.read_text(encoding='utf-8'))
    finally:
        os.unlink(listed.name)


def main(repository: Path, report: Path) -> None:
    files = sorted(item.relative_to(repository).as_posix() for item in repository.rglob('*')
                   if item.is_file() and not item.is_symlink())
    stubs: dict[str, str] = {}
    errors: list[str] = []
    for name in files:
        if name.endswith(PYTHON):
            try:
                stubs[name] = stub_python((repository / name).read_text(encoding='utf-8'))
            except (SyntaxError, UnicodeDecodeError, ValueError) as exc:
                errors.append(f'{name}: {type(exc).__name__}: {exc}')
    os.chdir(repository)
    with tempfile.TemporaryDirectory() as temporary:
        for label, suffixes, command in (
                ('Java', JAVA, ['java', str(HERE / 'UnitStubs.java')]),
                ('JavaScript/TypeScript', SCRIPT, ['node', str(HERE / 'unit-stubs.mjs')])):
            selected = [name for name in files if name.endswith(suffixes)
                        and not name.endswith('.d.ts')]
            if not selected:
                continue
            try:
                result = _run(command, selected, Path(temporary) / f'{label[:4]}.json')
            except (OSError, subprocess.SubprocessError, ValueError) as exc:
                errors.append(f'{label}: {type(exc).__name__}: {exc}')
                continue
            stubs.update(result.get('stubs', {}))
            errors.extend(result.get('errors', []))
        # Declarations already: they are what a stub would be.
        for name in files:
            if name.endswith('.d.ts'):
                stubs[name] = (repository / name).read_text(encoding='utf-8', errors='replace')
    kept: dict[str, str] = {}
    total = 0
    for name in sorted(stubs):
        size = len(stubs[name].encode())
        if total + size > MAX_TOTAL_BYTES:
            continue
        kept[name] = stubs[name]
        total += size
    skipped = [name for name in files if name not in kept]
    report.write_text(json.dumps({'stubs': kept, 'skipped': skipped, 'errors': errors[:200]}),
                      encoding='utf-8')


if __name__ == '__main__':
    main(Path(sys.argv[1]), Path(sys.argv[2]))
