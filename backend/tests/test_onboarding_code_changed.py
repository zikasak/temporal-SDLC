"""An onboarding that changed the existing code for a bug the user confirmed: its review
findings about those changes, and about the unit tests they break, have authors who may
correct them; and a test corrected for a finding is not reverted only because the existing
code fails it."""
from types import SimpleNamespace

import pytest
from temporalio import workflow

from app.diagnosis import agent as diagnosis
from app.implementation import agent as implementation
from app.implementation.activities import code_change_allowed
from app.review import agent as review

REVIEW = {'attempt': 2, 'review': {'findings': [{'summary': 'S', 'reason': 'R'}]}}
LANGUAGE = {'label': 'Java', 'report_pattern': '*.xml'}


@pytest.mark.parametrize('changed', [False, True])
def test_a_review_correction_may_change_the_code_the_onboarding_already_changed(changed):
    inputs = {'onboarding': True, 'repair': REVIEW,
              **({'existing_code_changed': True} if changed else {})}
    assert code_change_allowed(inputs) is changed
    assert implementation.repair_prompt(inputs) == (
        implementation.ONBOARDING_CHANGED_REVIEW_PROMPT if changed
        else implementation.ONBOARDING_REVIEW_PROMPT)
    # So may a repair of the failed checks, which no longer excludes the tests it broke.
    checks = {**inputs, 'repair': {'attempt': 1, 'instructions': 'I', 'checks': 'FAILED'}}
    assert code_change_allowed(checks) is changed
    assert implementation.repair_prompt(checks) == (
        implementation.ONBOARDING_CHANGED_CHECKS_REPAIR_PROMPT if changed
        else implementation.ONBOARDING_CHECKS_REPAIR_PROMPT)
    # A repair of failed contract tests still keeps the code unless the user confirms a bug.
    repair = {**inputs, 'repair': {'attempt': 1, 'instructions': 'I'}}
    assert not code_change_allowed(repair)


def test_the_review_sends_findings_about_broken_unit_tests_to_their_author():
    base = {'onboarding': True}
    assert review.ONBOARDING_CODE_CHANGED_PROMPT not in review.prompt(base, 'Java')
    assert review.ONBOARDING_CODE_CHANGED_PROMPT in review.prompt(
        {**base, 'existing_code_changed': True}, 'Java')


def test_the_diagnosis_knows_which_tests_a_review_finding_asked_for():
    assert diagnosis.REVIEW_FINDINGS_PROMPT not in diagnosis.prompt({'onboarding': True},
                                                                   LANGUAGE)
    findings = [{'summary': 'Fetch the queued job', 'path': 'tests/ConversionTest.java'}]
    generated = diagnosis.prompt({'review_findings': findings}, LANGUAGE)
    assert diagnosis.REVIEW_FINDINGS_PROMPT in generated
    assert diagnosis.ONBOARDING_FINDINGS_PROMPT not in generated
    onboarding = diagnosis.prompt({'onboarding': True, 'review_findings': findings}, LANGUAGE)
    assert diagnosis.ONBOARDING_FINDINGS_PROMPT in onboarding


@pytest.mark.parametrize('changed, checks, correcting', [
    (False, ['implementation'], ('implementation', 'tests')),
    (True, ['implementation', 'unit_tests'], ('implementation', 'tests', 'unit_tests')),
])
def test_an_onboarding_that_changed_the_code_has_an_author_of_its_unit_tests(
        monkeypatch, changed, checks, correcting):
    from app.delivery.flow.review import ReviewRounds
    from app.delivery.flow.verification import Verification

    class Flow(ReviewRounds, Verification):
        pass

    monkeypatch.setattr(workflow, 'patched', lambda _: True)
    flow = Flow()
    flow.spec = SimpleNamespace(onboarding=True)
    flow.progress = SimpleNamespace(existing_code_changed=changed)
    assert flow._checks_authors() == checks
    assert flow._correcting_authors() == correcting
    # A delivery recorded before the change keeps its authors.
    monkeypatch.setattr(workflow, 'patched', lambda _: False)
    assert flow._checks_authors() == ['implementation']
