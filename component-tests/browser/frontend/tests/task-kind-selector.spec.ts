import type { Locator, Page, Request } from '@playwright/test';
import { test, expect, fixture } from './support';

const ENTRY = '/?mode=requirements&session_id=requirements-session-7d3e9a1c5b8f4e2a9d6c0b1f3e5a7c9d';
const MESSAGES = /\/api\/requirements\/sessions\/[^/]+\/messages$/;

// The four kinds of task, as the selector offers them.
const KINDS: Record<string, RegExp> = {
  // Anchored at the start of the label, so that a bugfix label such as
  // "Bugfix (no API change)" never matches the API-change pattern.
  new_service: /^\W*new\s+service/i,
  api_change: /^\W*api\s*change/i,
  bugfix: /^\W*bug\s*-?\s*fix/i,
  docs: /^\W*doc/i,
};

/** Open the requirements session with the session fixture `name` (the default without one)
 * and the panel's session details: a phone shows them only in the dialog its Details
 * button opens. */
async function openSession(page: Page, name?: string): Promise<Locator> {
  await fixture(page, 'getAuthMe');
  await fixture(page, 'getWorkflows');
  await fixture(page, 'getRequirementsSessionsBySessionId', name);
  await fixture(page, 'postRequirementsSessionsBySessionIdMessages');
  const phone = test.info().project.name === 'phone';
  await page.goto(`${ENTRY}#${phone ? 'narrow' : 'wide'}`);
  if (phone) await page.getByRole('button', { name: 'Details', exact: true }).tap();
  const selector = page.getByRole('combobox', { name: 'Task kind', exact: true });
  await expect(selector).toBeVisible();
  return selector;
}

/** The value of the selector's option for a kind; each of the four kinds is offered once. */
async function optionValue(selector: Locator, kind: string): Promise<string> {
  const option = selector.locator('option', { hasText: KINDS[kind] });
  await expect(option, `the selector offers the kind ${kind}`).toHaveCount(1);
  return option.evaluate((element) => (element as HTMLOptionElement).value);
}

function isMessage(request: Request): boolean {
  return request.method() === 'POST' && MESSAGES.test(new URL(request.url()).pathname);
}

test.describe('the task kind selector in the session panel', () => {
  test('offers the four kinds and sets the first kind by a chat message',
    { tag: ['@desktop', '@phone'] }, async ({ page }) => {
      // requirement: FR-273
      const selector = await openSession(page, 'nokind');
      await expect(selector).toBeEnabled();
      for (const kind of Object.keys(KINDS)) {
        await optionValue(selector, kind);
      }
      const apiChange = await optionValue(selector, 'api_change');

      const sent = page.waitForRequest(isMessage, { timeout: 5000 });
      await selector.selectOption(apiChange);
      const request = await sent.catch(() => null);
      expect(request, 'choosing a kind sent no message to the interviewer').not.toBeNull();
      expect(request!.postData() ?? '').toMatch(/api[ _-]?change/i);

      // The interviewer records the kind; the panel shows the kind it recorded.
      await fixture(page, 'getRequirementsSessionsBySessionId', 'apichange');
      await expect(selector).toHaveValue(apiChange, { timeout: 15000 });
    });

  test('changes a recorded kind by a chat message and sends nothing for the recorded kind',
    { tag: ['@desktop', '@phone'] }, async ({ page }) => {
      // requirement: FR-273
      const selector = await openSession(page, 'apichange');
      await expect(selector).toBeEnabled();
      const apiChange = await optionValue(selector, 'api_change');
      const bugfix = await optionValue(selector, 'bugfix');
      await expect(selector).toHaveValue(apiChange);

      const messages: Request[] = [];
      page.on('request', (request) => {
        if (isMessage(request)) messages.push(request);
      });
      await selector.selectOption(apiChange);
      await page.waitForTimeout(1000);
      expect(messages, 'choosing the recorded kind sent a message').toHaveLength(0);

      const sent = page.waitForRequest(isMessage, { timeout: 5000 });
      await selector.selectOption(bugfix);
      const request = await sent.catch(() => null);
      expect(request, 'choosing another kind sent no message to the interviewer').not.toBeNull();
      expect(request!.postData() ?? '').toMatch(/bug\s*-?\s*fix/i);
    });

  test('is enabled while a kind is recorded',
    { tag: ['@desktop', '@phone'] }, async ({ page }) => {
      // requirement: FR-273
      const selector = await openSession(page);
      await expect(selector).toBeEnabled();
      await expect(selector).toHaveValue(await optionValue(selector, 'bugfix'));
    });

  test('is disabled while the interviewer answers a turn',
    { tag: ['@desktop', '@phone'] }, async ({ page }) => {
      // requirement: FR-273
      const selector = await openSession(page, 'busy');
      await expect(selector).toBeDisabled();
    });

  test('is disabled once the session is finalized',
    { tag: ['@desktop', '@phone'] }, async ({ page }) => {
      // requirement: FR-273
      const selector = await openSession(page, 'completed');
      await expect(selector).toBeDisabled();
    });
});
