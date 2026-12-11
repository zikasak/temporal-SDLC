import type { Page } from '@playwright/test';
import { test, expect, fixture } from './support';

const ENTRY = '/?mode=requirements&session_id=requirements-session-7d3e9a1c5b8f4e2a9d6c0b1f3e5a7c9d';

async function openInterview(page: Page, name?: string): Promise<void> {
  await fixture(page, 'getAuthMe');
  await fixture(page, 'getWorkflows');
  await fixture(page, 'getRequirementsSessionsBySessionId', name);
  await page.goto(ENTRY);
  await expect(page.getByRole('region', { name: 'Interview', exact: true })).toBeVisible();
}

test.describe('questions of an interview that is over', () => {
  test('are not offered and no message input is shown once the session is complete',
    { tag: ['@desktop', '@phone'] }, async ({ page }) => {
      // requirement: FR-274
      await openInterview(page, 'completed');
      // The status is shown only once the session has loaded.
      const interview = page.getByRole('region', { name: 'Interview', exact: true });
      await expect(interview.getByText('Complete', { exact: true })).toBeVisible();
      await expect(page.getByRole('button', { name: 'Send answers', exact: true })).toHaveCount(0);
      await expect(page.getByRole('radio')).toHaveCount(0);
      await expect(page.getByRole('textbox', { name: 'Message', exact: true })).toHaveCount(0);
    });
});

test.describe('a flow panel', () => {
  test('shows no page title or introduction', { tag: ['@desktop', '@phone'] }, async ({ page }) => {
    // requirement: FR-275
    await openInterview(page);
    const panel = page.getByRole('dialog', { name: 'Requirements interview', exact: true });
    await expect(panel.getByRole('heading', { level: 1 })).toHaveCount(0);
    await expect(panel.getByText('Choose the repository and say what needs to be done')).toHaveCount(0);
  });
});

test.describe('the session details on a phone', () => {
  test('are behind a button in the panel bar and Escape closes only their dialog',
    { tag: ['@phone'] }, async ({ page }) => {
      // requirement: FR-276
      await openInterview(page);
      const panel = page.getByRole('dialog', { name: 'Requirements interview', exact: true });
      await expect(panel.getByText('requirements-session-7d3e9a1c5b8f4e2a9d6c0b1f3e5a7c9d')).toBeHidden();

      await panel.getByRole('button', { name: 'Details', exact: true }).tap();
      const details = page.getByRole('dialog', { name: 'Details', exact: true });
      await expect(details.getByText('requirements-session-7d3e9a1c5b8f4e2a9d6c0b1f3e5a7c9d')).toBeVisible();

      await page.keyboard.press('Escape');
      await expect(details).toBeHidden();
      await expect(panel).toBeVisible();
    });
});
