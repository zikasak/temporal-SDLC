import type { Locator, Page } from '@playwright/test';
import { test, expect, fixture, expectFullyVisible, settle } from './support';

const ENTRY = '/?mode=requirements&session_id=requirements-session-7d3e9a1c5b8f4e2a9d6c0b1f3e5a7c9d';

async function openInterview(page: Page): Promise<Locator> {
  await fixture(page, 'getAuthMe');
  await fixture(page, 'getWorkflows');
  await fixture(page, 'getRequirementsSessionsBySessionId');
  await page.goto(ENTRY);
  const answer = page.getByRole('region', { name: 'Your answer', exact: true });
  await expect(answer).toBeVisible();
  return answer;
}

/** Press the way the window's input does: a mouse click, or a tap on a touch screen. */
async function press(locator: Locator): Promise<void> {
  if (test.info().project.use.hasTouch) {
    await locator.tap();
  } else {
    await locator.click();
  }
}

test.describe('the answer area at the bottom of an interview', () => {
  test('is under the interview and its input is in the window when the interview opens',
    { tag: ['@desktop', '@tablet', '@phone'] }, async ({ page }) => {
      // requirement: FR-266, NFR-15
      const answer = await openInterview(page);
      const interview = page.getByRole('region', { name: 'Interview', exact: true });
      const input = answer.getByRole('textbox', { name: 'Message', exact: true });
      await settle(page);
      await expectFullyVisible(input);
      await expectFullyVisible(answer.getByRole('button', { name: 'Send answers', exact: true }));
      const answerTop = (await answer.boundingBox())!.y;
      const interviewTop = (await interview.boundingBox())!.y;
      expect(answerTop).toBeGreaterThan(interviewTop);
    });

  test('shows the questions above the input, which waits until they are answered',
    { tag: ['@desktop', '@phone'] }, async ({ page }) => {
      // requirement: FR-267
      const answer = await openInterview(page);
      const questions = answer.getByRole('tablist', { name: 'Open questions', exact: true });
      const input = answer.getByRole('textbox', { name: 'Message', exact: true });
      await expect(input).toBeDisabled();
      expect((await questions.boundingBox())!.y).toBeLessThan((await input.boundingBox())!.y);
    });
});

test.describe('several questions are tabs', () => {
  test('one question is shown at a time and pressing a tab shows its question',
    { tag: ['@desktop', '@tablet', '@phone'] }, async ({ page }) => {
      // requirement: FR-268
      const answer = await openInterview(page);
      const tabs = answer.getByRole('tab');
      await expect(tabs).toHaveCount(3);
      await expect(tabs.nth(0)).toHaveAttribute('aria-selected', 'true');
      const first = answer.getByRole('radio', { name: 'The interview history covers the popup', exact: true });
      const second = answer.getByRole('radio', { name: 'Yes, keep the content as it is', exact: true });
      await expect(first).toBeVisible();
      await expect(second).toBeHidden();

      await press(tabs.nth(1));
      await expect(tabs.nth(1)).toHaveAttribute('aria-selected', 'true');
      await expect(second).toBeVisible();
      await expect(first).toBeHidden();
    });

  test('a chosen answer is kept when switching and its tab is marked answered',
    { tag: ['@desktop', '@phone'] }, async ({ page }) => {
      // requirement: FR-268
      const answer = await openInterview(page);
      const tabs = answer.getByRole('tab');
      const first = answer.getByRole('radio', { name: 'The interview history covers the popup', exact: true });
      await press(first);
      await expect(first).toBeChecked();
      await expect(tabs.nth(0)).toContainText('answered');
      await expect(answer.getByText('1 of 3 answered', { exact: true })).toBeVisible();

      await press(tabs.nth(2));
      await press(tabs.nth(0));
      await expect(first).toBeChecked();
      await expect(answer.getByRole('button', { name: 'Send answers', exact: true })).toBeDisabled();
    });

  test('the arrow keys move between the tabs',
    { tag: ['@desktop'] }, async ({ page }) => {
      // requirement: FR-268
      const answer = await openInterview(page);
      const tabs = answer.getByRole('tab');
      await tabs.nth(0).focus();
      await page.keyboard.press('ArrowRight');
      await expect(tabs.nth(1)).toHaveAttribute('aria-selected', 'true');
      await expect(tabs.nth(1)).toBeFocused();
      await page.keyboard.press('ArrowLeft');
      await page.keyboard.press('ArrowLeft');
      await expect(tabs.nth(2)).toHaveAttribute('aria-selected', 'true');
    });
});
