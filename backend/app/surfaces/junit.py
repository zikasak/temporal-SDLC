"""The JUnit XML a surface's run script writes to $REPORT_DIR, as test results.

Test identity comes from the report, not from the test sources: a test is its class name
and name, with the hash of the test file the report names, when it names one and the file
exists (FR-331, TR-33). The platform never parses a language's test sources for it.
"""

import hashlib
from dataclasses import dataclass
from pathlib import Path
from xml.etree import ElementTree

MAX_REPORT_BYTES = 8 * 1024 * 1024
MAX_REPORTS = 200
MAX_CASES = 20_000


@dataclass(frozen=True)
class Case:
    class_name: str
    name: str
    outcome: str  # passed, failed, error or skipped
    message: str = ''
    # The test file the report names, relative to the checkout, and its content hash.
    file: str | None = None
    file_hash: str | None = None

    @property
    def identity(self) -> str:
        """Which test this is, stable while its file is untouched."""
        base = f'{self.class_name}#{self.name.partition("[")[0].strip()}'
        return f'{base}@{self.file_hash[:12]}' if self.file_hash else base


class ReportError(ValueError):
    pass


def _file_hash(root: Path | None, file: str | None) -> str | None:
    if root is None or not file or file.startswith('/') or '..' in file.split('/'):
        return None
    path = root / file
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 4 * 1024 * 1024:
            return None
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def parse_report(data: bytes, root: Path | None = None) -> list[Case]:
    """The test cases of one JUnit XML report. `root` is the checkout the report's file
    attributes are relative to."""
    if len(data) > MAX_REPORT_BYTES:
        raise ReportError('A JUnit report is larger than the limit.')
    if b'<!DOCTYPE' in data[:4096].upper() or b'<!ENTITY' in data.upper():
        raise ReportError('A JUnit report may not declare entities.')
    try:
        tree = ElementTree.fromstring(data)
    except ElementTree.ParseError:
        raise ReportError('A JUnit report is not valid XML.') from None
    cases: list[Case] = []
    for element in tree.iter('testcase'):
        if len(cases) >= MAX_CASES:
            break
        outcome, message = 'passed', ''
        for child in element:
            if child.tag in ('failure', 'error', 'skipped'):
                outcome = 'failed' if child.tag == 'failure' else child.tag
                message = (child.get('message') or (child.text or '')).strip()[:500]
                break
        file = element.get('file')
        cases.append(Case(
            class_name=element.get('classname') or '', name=element.get('name') or '',
            outcome=outcome, message=message, file=file, file_hash=_file_hash(root, file)))
    return cases


def parse_directory(directory: Path, root: Path | None = None) -> list[Case]:
    """Every report directly inside `directory` ($REPORT_DIR). No report is an error: a
    run script that wrote none gave the platform nothing to judge."""
    reports = sorted(path for path in directory.glob('*.xml')
                     if path.is_file() and not path.is_symlink())[:MAX_REPORTS]
    if not reports:
        raise ReportError('The run script wrote no JUnit XML to $REPORT_DIR.')
    cases: list[Case] = []
    for report in reports:
        try:
            # The size is checked before the file is read into memory.
            if report.stat().st_size > MAX_REPORT_BYTES:
                raise ReportError('A JUnit report is larger than the limit.')
            data = report.read_bytes()
        except OSError:
            raise ReportError('A JUnit report cannot be read.') from None
        cases.extend(parse_report(data, root))
    if not cases:
        raise ReportError('The JUnit reports hold no test.')
    return cases


def summary(cases: list[Case]) -> dict[str, int]:
    counts = {'tests': len(cases), 'passed': 0, 'failures': 0, 'errors': 0, 'skipped': 0}
    for case in cases:
        key = {'passed': 'passed', 'failed': 'failures', 'error': 'errors',
               'skipped': 'skipped'}[case.outcome]
        counts[key] += 1
    return counts
