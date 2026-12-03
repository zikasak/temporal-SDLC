"""The parts of a GitHub webhook delivery the backend trusts before acting on it
(app.github.webhooks): its signature, whether a comment mentions the app, and the pull
request a comment or pull_request event names (FR-42, FR-44, FR-45, FR-49, FR-104,
FR-216)."""
import hashlib
import hmac

import pytest

from app.github import webhooks
from app.github.webhooks import InvalidEvent

SECRET = 'webhook-secret'
BODY = b'{"action":"created"}'


def _sign(payload: bytes, secret: str = SECRET) -> str:
    return 'sha256=' + hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()


def test_a_signature_matches_only_the_hmac_of_the_raw_body_with_the_secret():
    signature = _sign(BODY)
    assert webhooks.signature_matches(SECRET, BODY, signature)
    # GitHub sends lower case; upper case and surrounding spaces are the same digest.
    assert webhooks.signature_matches(SECRET, BODY, 'sha256=' + signature[7:].upper() + ' ')
    assert not webhooks.signature_matches(SECRET, BODY + b' ', signature)
    assert not webhooks.signature_matches('other-secret', BODY, signature)


@pytest.mark.parametrize('signature', [
    None, '', 'sha1=' + 'a' * 40, 'sha256=', 'sha256=' + 'a' * 63, 'sha256=' + 'g' * 64,
    'sha256=' + 'a' * 65, _sign(BODY)[7:], 'sha256=' + 'é' * 64,
])
def test_malformed_signatures_never_match(signature):
    assert not webhooks.signature_matches(SECRET, BODY, signature)


@pytest.mark.parametrize('body', [
    '@sdlc-app please fix', 'Hey @SDLC-App, fix it', '@sdlc-app[bot] fix',
    'line one\n@sdlc-app: retry', '(@sdlc-app)',
])
def test_a_mention_of_the_app_is_found_in_any_case(body):
    assert webhooks.mentions(body, 'sdlc-app')


@pytest.mark.parametrize('body', [
    'sdlc-app without at', '@sdlc-application', '@sdlc-app-two', 'me@sdlc-app',
    'user@@sdlc-app', 'https://example.com/@sdlc-app', 'path/@sdlc-app', '@sdlc_app',
])
def test_text_that_only_resembles_a_mention_is_not_one(body):
    assert not webhooks.mentions(body, 'sdlc-app')


def _comment_payload(event: str = 'issue_comment', **comment) -> dict:
    payload = {
        'action': 'created',
        'comment': {'id': 42, 'body': '@app fix it', 'user': {'login': 'alice'},
                    'html_url': 'https://github.com/acme/shop/pull/7#issuecomment-42',
                    **comment},
        'repository': {'full_name': 'acme/shop'},
    }
    pull = {'number': 7, 'state': 'open', 'user': {'login': 'app[bot]'}}
    if event == 'issue_comment':
        payload['issue'] = {**pull, 'pull_request': {'url': 'x'}}
    else:
        payload['pull_request'] = pull
    return payload


def test_a_conversation_comment_on_a_pull_request_is_parsed():
    comment = webhooks.parse_comment('issue_comment', _comment_payload())
    assert comment == webhooks.Comment(
        'conversation', 42, '@app fix it',
        'https://github.com/acme/shop/pull/7#issuecomment-42', 'alice', 'acme/shop', 7,
        'open', 'app[bot]', 42)


def test_an_inline_reply_is_threaded_under_the_comment_it_answers():
    comment = webhooks.parse_comment('pull_request_review_comment', _comment_payload(
        'pull_request_review_comment', in_reply_to_id=40,
        html_url='https://github.com/acme/shop/pull/7#discussion_r42'))
    assert (comment.comment_type, comment.comment_id, comment.thread_id) == ('review', 42, 40)


def test_a_comment_url_on_another_repository_is_replaced_by_the_pull_requests_own():
    conversation = webhooks.parse_comment('issue_comment', _comment_payload(
        html_url='https://evil.example/acme/shop/pull/7'))
    review = webhooks.parse_comment('pull_request_review_comment', _comment_payload(
        'pull_request_review_comment', html_url=None, in_reply_to_id=0))
    assert conversation.url == 'https://github.com/acme/shop/pull/7#issuecomment-42'
    assert review.url == 'https://github.com/acme/shop/pull/7#discussion_r42'
    assert review.thread_id == 42


def test_a_comment_body_is_kept_up_to_its_limit():
    comment = webhooks.parse_comment('issue_comment', _comment_payload(
        body='x' * (webhooks.BODY_CHARS + 10)))
    assert comment.body == 'x' * webhooks.BODY_CHARS


def test_a_comment_on_an_issue_is_not_a_pull_request_comment():
    payload = _comment_payload()
    del payload['issue']['pull_request']
    assert webhooks.parse_comment('issue_comment', payload) is None


@pytest.mark.parametrize('change', [
    lambda p: p.pop('comment'),
    lambda p: p.pop('repository'),
    lambda p: p['comment'].update(id='42'),
    lambda p: p['comment'].update(id=0),
    lambda p: p['comment'].update(id=True),
    lambda p: p['comment'].update(body=None),
    lambda p: p['comment'].update(user={}),
    lambda p: p['repository'].update(full_name='not a repository'),
    lambda p: p['issue'].update(number=-1),
    lambda p: p['issue'].update(state=None),
])
def test_a_comment_event_without_its_required_fields_is_invalid(change):
    payload = _comment_payload()
    change(payload)
    with pytest.raises(InvalidEvent):
        webhooks.parse_comment('issue_comment', payload)


async def test_mention_candidates_ignore_events_that_are_not_new_mentions_of_the_app():
    connection = {'app_slug': 'app'}
    for event, payload in [
        ('push', _comment_payload()),
        (None, _comment_payload()),
        ('issue_comment', {**_comment_payload(), 'action': 'edited'}),
        ('issue_comment', _comment_payload(body='no mention here')),
        ('issue_comment', _comment_payload(user={'login': 'APP[bot]'})),
        ('issue_comment', {**_comment_payload(), 'issue': {
            'number': 7, 'state': 'open', 'user': {'login': 'alice'}, 'pull_request': {}}}),
    ]:
        # Each is ignored before the backend's storage is consulted.
        assert await webhooks.mention_candidate(connection, event, payload) is None


def test_a_closed_pull_request_reports_whether_it_was_merged():
    base = {'repository': {'full_name': 'acme/shop'}}
    assert webhooks.parse_closed_pull_request(
        {**base, 'action': 'closed', 'pull_request': {'number': 7, 'merged': True}}
    ) == webhooks.ClosedPullRequest('acme/shop', 7, True)
    assert webhooks.parse_closed_pull_request(
        {**base, 'action': 'closed', 'pull_request': {'number': 7, 'merged_at': '2026-01-01'}}
    ).merged
    assert not webhooks.parse_closed_pull_request(
        {**base, 'action': 'closed', 'pull_request': {'number': 7, 'merged': False,
                                                      'merged_at': None}}).merged
    assert webhooks.parse_closed_pull_request(
        {**base, 'action': 'opened', 'pull_request': {'number': 7}}) is None
    with pytest.raises(InvalidEvent):
        webhooks.parse_closed_pull_request(
            {**base, 'action': 'closed', 'pull_request': {'number': '7'}})
    with pytest.raises(InvalidEvent):
        webhooks.parse_closed_pull_request({'action': 'closed', 'pull_request': {'number': 7}})


@pytest.mark.parametrize('action', sorted(webhooks.CONFLICT_ACTIONS))
def test_actions_that_can_cause_a_base_conflict_name_the_open_pull_request(action):
    payload = {'action': action, 'repository': {'full_name': 'acme/shop'},
               'pull_request': {'number': 7, 'state': 'open'}}
    assert webhooks.parse_changed_pull_request(payload) == ('acme/shop', 7)
    del payload['pull_request']['state']
    assert webhooks.parse_changed_pull_request(payload) == ('acme/shop', 7)


@pytest.mark.parametrize('payload', [
    {'action': 'closed', 'repository': {'full_name': 'acme/shop'},
     'pull_request': {'number': 7, 'state': 'closed'}},
    {'action': 'labeled', 'repository': {'full_name': 'acme/shop'},
     'pull_request': {'number': 7, 'state': 'open'}},
    {'action': 'synchronize', 'repository': {'full_name': 'acme/shop'},
     'pull_request': {'number': 7, 'state': 'closed'}},
    {'action': 'synchronize', 'repository': {'full_name': 'acme/shop'}},
    {'action': 'synchronize', 'repository': {'full_name': '../x'},
     'pull_request': {'number': 7}},
    {'action': 'synchronize', 'repository': {'full_name': 'acme/shop'},
     'pull_request': {'number': 0}},
])
def test_other_pull_request_changes_need_no_conflict_check(payload):
    assert webhooks.parse_changed_pull_request(payload) is None
