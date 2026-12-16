"""The administrator's decisions on runner digests, and what they set going: the delivery
waiting for one, and the notice of a rejection to the repository."""

import logging
from typing import Any

from app.github import client as github_client
from app.github import service as github_service
from app.github.errors import GitHubError
from app.surfaces import approvals

logger = logging.getLogger(__name__)

# The name of the signal that hands a decision to the delivery waiting for it.
DECISION_SIGNAL = 'runner_decided'


async def list_approvals(repository: str | None = None,
                         status: str | None = None) -> list[dict[str, Any]]:
    return [approvals.view(row) for row in await approvals.list_rows(repository, status)]


async def _delivery_pull_request(workflow_id: str) -> int | None:
    """The number of the delivery's pull request, when it has one: read from the running
    workflow; None when Temporal does not answer."""
    from app.temporal.client import connect_temporal

    try:
        client = await connect_temporal()
        state = await client.get_workflow_handle(workflow_id).query('get_state')
        progress = state.get('progress') if isinstance(state, dict) else None
        pull = progress.get('pull_request') if isinstance(progress, dict) else None
        number = pull.get('number') if isinstance(pull, dict) else None
        return number if type(number) is int and number > 0 else None
    except Exception:  # noqa: BLE001 - the notice falls back to an issue
        logger.info('Could not read the pull request of %s', workflow_id, exc_info=True)
        return None


def _notice_text(row: dict[str, Any], login: str) -> str:
    return (f"The administrator ({login}) rejected the runner code of the surface "
            f"`{row['surface']}` (digest `{row['digest']}`).\n\n"
            "The runner files that digest covers are not run by this app's deliveries, and a "
            "delivery that depends on them is cancelled. Change the files to propose another "
            "version.")


async def _notify_rejection(row: dict[str, Any], login: str) -> dict[str, Any]:
    """Tell the repository of a rejection: a comment on the app's open pull request that
    introduced the runner files, or else an issue. A missing permission is recorded and the
    rejection stands."""
    full_name = row['full_name']
    number = row['pull_request']
    if number is None and row['delivery_workflow_id']:
        number = await _delivery_pull_request(row['delivery_workflow_id'])
    text = _notice_text(row, login)
    try:
        token = await github_service._token()  # noqa: SLF001 - the connector's own token
        if number is not None:
            url = await github_client.comment_on_pull_request(token, full_name, number, text)
            return await approvals.set_rejection_notice(row['id'], 'pull_request_comment', url)
        url = await github_client.create_issue(
            token, full_name, f"Runner code of surface {row['surface']} rejected", text)
        return await approvals.set_rejection_notice(row['id'], 'issue', url)
    except GitHubError as exc:
        if exc.status_code == 403:
            return await approvals.set_rejection_notice(row['id'], 'permission_missing', None)
        logger.warning('The rejection of %s/%s was not announced: %s', full_name,
                       row['surface'], exc)
    return row


async def _signal_delivery(row: dict[str, Any], decision: str) -> None:
    """Pass a decision on to the delivery waiting for it; one that is not waiting (or no
    longer exists) has nothing to do with it."""
    from app.temporal.client import connect_temporal

    try:
        client = await connect_temporal()
        await client.get_workflow_handle(row['delivery_workflow_id']).signal(
            DECISION_SIGNAL, {'surface': row['surface'], 'digest': row['digest'],
                              'decision': decision})
    except Exception:  # noqa: BLE001 - the decision is recorded either way
        logger.info('Delivery %s was not told of the decision', row['delivery_workflow_id'],
                    exc_info=True)


async def decide(full_name: str, surface: str, digest: str, decision: str,
                 login: str) -> dict[str, Any]:
    """Record a decision. Raises approvals.NotFound, approvals.NotCurrent or
    approvals.Invalid. The decision a digest already has changes nothing.

    Every delivery that saw the digest on its branch is told of it, not one of them: the
    decision applies to the digest wherever it was seen. A rejection is announced on each
    of those deliveries' pull requests, or, when no delivery saw the digest, once on the
    pull request or issue of the row the decision was made on."""
    row, changed, current = await approvals.decide(full_name, surface, digest, decision, login)
    if not changed:
        return approvals.view(row)
    deliveries: dict[str, dict[str, Any]] = {}
    for item in current:
        if item['delivery_workflow_id'] and item['source'] == 'delivery_branch':
            deliveries.setdefault(item['delivery_workflow_id'], item)
    for item in deliveries.values():
        await _signal_delivery(item, decision)
    if decision == 'reject':
        done: dict[int, dict[str, Any]] = {}
        outcome: dict[str, Any] | None = None
        for item in (deliveries.values() or [row]):
            notified = await _notify_rejection(item, login)
            done[item['id']] = notified
            if outcome is None and notified.get('rejection_notice'):
                outcome = notified
        # Every row of the decided digest, the one answered included, reports how the
        # repository was told, whichever delivery's pull request the notice went to.
        if outcome is not None:
            for item in [row, *current]:
                if item['id'] in done:
                    continue
                done[item['id']] = await approvals.set_rejection_notice(
                    item['id'], outcome['rejection_notice'], outcome.get('rejection_notice_url'))
        row = done.get(row['id'], row)
    return approvals.view(row)
