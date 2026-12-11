import type { Locator, Page } from '@playwright/test';
import { test, expect, fixture, expectFullyVisible, settle } from './support';

const ENTRY = '/?mode=requirements&session_id=requirements-session-7d3e9a1c5b8f4e2a9d6c0b1f3e5a7c9d';

async function openInterview(page: Page, session: string, index = ''): Promise<Locator> {
  await fixture(page, 'getAuthMe');
  await fixture(page, 'getWorkflows');
  await fixture(page, 'getRequirementsSessionsBySessionId', session || undefined);
  await fixture(page, 'getMentionsBySessionId', index || undefined);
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

function picker(page: Page): Locator {
  return page.getByRole('listbox', { name: 'Mention a file, folder or skill', exact: true });
}

test.describe('the mention picker', () => {
  test('opens on an at sign above the input and narrows as the user types',
    { tag: ['@desktop', '@tablet', '@phone'] }, async ({ page }) => {
      // requirement: FR-298, TR-20
      const answer = await openInterview(page, 'nokind');
      const input = answer.getByRole('textbox', { name: 'Message', exact: true });
      await press(input);
      await input.pressSequentially('See @');
      const list = picker(page);
      await expect(list.getByRole('option', { name: 'review Repository skill', exact: true })).toBeVisible();
      await expect(list.getByRole('option', { name: 'docs/', exact: true })).toBeVisible();
      await input.pressSequentially('config');
      await expect(list.getByRole('option')).toHaveText(['backend/app/config.py']);
      await settle(page);
      await expectFullyVisible(list);
    });

  test('Enter inserts the chosen mention and Ctrl+Enter still sends',
    { tag: ['@desktop'] }, async ({ page }) => {
      // requirement: FR-298, FR-299
      const answer = await openInterview(page, 'nokind');
      await fixture(page, 'postRequirementsSessionsBySessionIdMessages');
      const input = answer.getByRole('textbox', { name: 'Message', exact: true });
      await input.click();
      await input.pressSequentially('Keep @notes');
      await expect(picker(page).getByRole('option', { name: 'docs/My notes.md', exact: true }))
        .toHaveAttribute('aria-selected', 'true');
      await page.keyboard.press('Enter');
      await expect(input).toHaveValue('Keep @`docs/My notes.md` ');
      await expect(picker(page)).toBeHidden();

      await input.pressSequentially('and @');
      const sent = page.waitForRequest((request) => request.method() === 'POST'
        && request.url().endsWith('/messages'));
      await page.keyboard.press('Control+Enter');
      expect((await sent).postDataJSON()).toEqual({ message: 'Keep @`docs/My notes.md` and @' });
    });

  test('a pressed option is inserted and the arrow keys move through the list',
    { tag: ['@desktop', '@phone'] }, async ({ page }) => {
      // requirement: FR-298
      const answer = await openInterview(page, 'nokind');
      const input = answer.getByRole('textbox', { name: 'Message', exact: true });
      await press(input);
      await input.pressSequentially('@app/');
      const list = picker(page);
      if (!test.info().project.use.hasTouch) {
        const options = list.getByRole('option');
        await expect(options.first()).toHaveAttribute('aria-selected', 'true');
        await page.keyboard.press('ArrowDown');
        await expect(options.nth(1)).toHaveAttribute('aria-selected', 'true');
      }
      await press(list.getByRole('option', { name: 'backend/app/main.py', exact: true }));
      await expect(input).toHaveValue('@backend/app/main.py ');
      await expect(input).toBeFocused();
    });

  test('Escape closes the list and leaves the text as typed',
    { tag: ['@desktop'] }, async ({ page }) => {
      // requirement: FR-298
      const answer = await openInterview(page, 'nokind');
      const input = answer.getByRole('textbox', { name: 'Message', exact: true });
      await input.click();
      await input.pressSequentially('mail @rea');
      await expect(picker(page)).toBeVisible();
      await page.keyboard.press('Escape');
      await expect(picker(page)).toBeHidden();
      await expect(input).toHaveValue('mail @rea');
      await expect(page.getByRole('dialog', { name: 'Requirements interview', exact: true })).toBeVisible();
    });

  test('says so while the repository is not checked out',
    { tag: ['@desktop'] }, async ({ page }) => {
      // requirement: FR-298
      const answer = await openInterview(page, 'nokind', 'notready');
      const input = answer.getByRole('textbox', { name: 'Message', exact: true });
      await input.click();
      await input.pressSequentially('@');
      await expect(page.getByText('Repository files are not available yet.', { exact: true })).toBeVisible();
    });

  test('works in an answer of one\'s own to the interviewer\'s question',
    { tag: ['@desktop', '@phone'] }, async ({ page }) => {
      // requirement: FR-298
      const answer = await openInterview(page, '');
      await press(answer.getByRole('radio', { name: 'Other' }).first());
      const own = answer.getByRole('textbox', { name: /^Your answer to: / }).first();
      await own.pressSequentially('Follow @skill:');
      await press(picker(page).getByRole('option', { name: 'style Global skill', exact: true }));
      await expect(own).toHaveValue('Follow @skill:style ');
    });
});

test.describe('mentions in the conversation', () => {
  test('are chips, and a file chip opens the file in a window that fits',
    { tag: ['@desktop', '@tablet', '@phone'] }, async ({ page }) => {
      // requirement: FR-300
      await openInterview(page, 'mentions');
      await fixture(page, 'getMentionsBySessionIdFile');
      const interview = page.getByRole('region', { name: 'Interview', exact: true });
      await expect(interview.getByRole('button', { name: 'Folder docs/', exact: true })).toBeVisible();
      await expect(interview.getByRole('button', { name: 'File docs/My notes.md', exact: true })).toBeVisible();
      await expect(interview.getByRole('button', { name: 'Skill review', exact: true })).toBeVisible();
      await press(interview.getByRole('button', { name: 'File backend/app/config.py', exact: true }));
      const viewer = page.getByRole('dialog', { name: 'backend/app/config.py', exact: true });
      await expect(viewer.getByText('SETTING_1 = 1', { exact: false })).toBeVisible();
      await settle(page);
      await expectFullyVisible(viewer.getByRole('button', { name: 'Close', exact: true }));
      await expectFullyVisible(viewer.locator('pre'));
      await press(viewer.getByRole('button', { name: 'Close', exact: true }));
      await expect(viewer).toBeHidden();
    });

  test('a folder chip lists the folder, whose entries open in turn',
    { tag: ['@desktop'] }, async ({ page }) => {
      // requirement: FR-300
      await openInterview(page, 'mentions');
      await fixture(page, 'getMentionsBySessionIdFile');
      const interview = page.getByRole('region', { name: 'Interview', exact: true });
      await interview.getByRole('button', { name: 'Folder docs/', exact: true }).click();
      const folder = page.getByRole('dialog', { name: 'docs/', exact: true });
      await expect(folder.getByRole('listitem')).toHaveText(['My notes.md', 'api.md']);
      await folder.getByRole('button', { name: 'api.md', exact: true }).click();
      await expect(page.getByRole('dialog', { name: 'docs/api.md', exact: true })).toBeVisible();
    });

  test('a skill chip opens the skill\'s instructions and files',
    { tag: ['@desktop', '@phone'] }, async ({ page }) => {
      // requirement: FR-300
      await openInterview(page, 'mentions');
      await fixture(page, 'getMentionsBySessionIdSkillsByName');
      await press(page.getByRole('button', { name: 'Skill review', exact: true }));
      const viewer = page.getByRole('dialog', { name: 'review', exact: true });
      await expect(viewer.getByRole('heading', { name: 'Review', exact: true })).toBeVisible();
      await expect(viewer.getByText('checklist.md', { exact: true })).toBeVisible();
    });
});
