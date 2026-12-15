"""How the results of a delivery's surface runs combine with the contract tests' (no I/O, so
the workflow code may import it)."""

from typing import Any

MAX_FAILURE_DETAILS = 50


def merge(first: dict[str, Any] | None, second: dict[str, Any]) -> dict[str, Any]:
    """The run of the platform's own HTTP contract tests, if there was one, and the run of
    the routed surfaces as one verification result: an error in either is an error, then
    a failure in either a failure. The first's tracked tests and exit status are kept."""
    if first is None:
        return second
    statuses = (first['status'], second['status'])
    status = ('error' if 'error' in statuses else 'failed' if 'failed' in statuses
              else first['status'])
    failures = [*first['test_failures'], *second['test_failures']]
    return {**first, 'status': status,
            **{key: first[key] + second[key]
               for key in ('tests', 'passed', 'failures', 'errors', 'skipped')},
            'duration_seconds': round(first['duration_seconds'] + second['duration_seconds'], 3),
            'test_failures': failures[:MAX_FAILURE_DETAILS],
            'details_truncated': first['details_truncated'] or second['details_truncated']
            or len(failures) > MAX_FAILURE_DETAILS,
            'error': first.get('error') or second.get('error'),
            'surfaces': second.get('surfaces', [])}
