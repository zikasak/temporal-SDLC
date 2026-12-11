import type { Locator, Page } from '@playwright/test';
import { test, expect, fixture } from './support';

const SETTINGS_ENTRY = '/?mode=settings';
const NOT_AVAILABLE = 'Not Available';

async function openSettings(page: Page, getSettingsCase?: string): Promise<void> {
  await fixture(page, 'getAuthMe');
  await fixture(page, 'getSettings', getSettingsCase);
  await fixture(page, 'getSkills');
  // The page may refresh stale or missing provider lists in the background after opening
  // (GET /settings/providers, not an operation with a fixture). Leave that request
  // pending, as a refresh that is still running, so the lists the page displays stay
  // those of the getSettings fixture. A page route takes precedence over the harness's.
  await page.route(/\/settings\/providers(\?.*)?$/, () => {
    /* never answered: the refresh is still running */
  });
  await page.goto(SETTINGS_ENTRY);
}

function select(page: Page, name: string): Locator {
  return page.getByRole('combobox', { name, exact: true });
}

/** The text of the option a select currently shows. */
function shown(box: Locator): Locator {
  return box.locator('option:checked');
}

/** Choose, in a select, the option whose text contains `text`, whatever its value is. */
async function choose(box: Locator, text: RegExp): Promise<void> {
  const value = await box.locator('option', { hasText: text }).first().getAttribute('value');
  expect(value, `the select offers no option matching ${text}`).not.toBeNull();
  await box.selectOption(value as string);
}

test.describe('settings selections that are not offered', () => {
  test('a model or thinking level the provider list does not offer shows Not Available and never (unavailable)',
    { tag: ['@desktop'] }, async ({ page }) => {
      // requirement: FR-305
      await openSettings(page);

      const chatModel = select(page, 'Chat model');
      const reviewModel = select(page, 'Requirements review model');
      const reviewThinking = select(page, 'Requirements review thinking level');
      await expect(chatModel).toBeVisible();

      // The chat's model is not in the displayed list.
      await expect(shown(chatModel)).toHaveText(NOT_AVAILABLE);
      // The review's model is offered, its thinking level is not.
      await expect(shown(reviewModel)).not.toHaveText(NOT_AVAILABLE);
      await expect(shown(reviewThinking)).toHaveText(NOT_AVAILABLE);

      await expect(page.locator('body')).not.toContainText('(unavailable)');
    });

  test('saving stays disabled until every selection that is not available is replaced by an available value',
    { tag: ['@desktop'] }, async ({ page }) => {
      // requirement: FR-306
      await openSettings(page);

      const save = page.getByRole('button', { name: 'Save settings', exact: true });
      const chatModel = select(page, 'Chat model');
      const chatThinking = select(page, 'Chat thinking level');
      const reviewThinking = select(page, 'Requirements review thinking level');
      await expect(chatModel).toBeVisible();
      await expect(shown(chatModel)).toHaveText(NOT_AVAILABLE);
      await expect(save).toBeDisabled();

      // The chat's model is replaced; the review's thinking level is still not offered.
      await choose(chatModel, /Pi Model/i);
      await choose(chatThinking, /default/i);
      await expect(shown(chatModel)).not.toHaveText(NOT_AVAILABLE);
      await expect(shown(reviewThinking)).toHaveText(NOT_AVAILABLE);
      await expect(save).toBeDisabled();

      await choose(reviewThinking, /^\s*high\s*$/i);
      await expect(shown(reviewThinking)).not.toHaveText(NOT_AVAILABLE);
      await expect(save).toBeEnabled();
    });

  test('with no list stored for the provider every selection shows Not Available and saving is disabled',
    { tag: ['@desktop'] }, async ({ page }) => {
      // requirement: FR-308
      await openSettings(page, 'empty');

      // The tab is open at once, with its controls.
      await expect(page.getByRole('button', { name: 'Refresh provider options', exact: true })).toBeVisible();
      for (const name of [
        'Chat model',
        'Chat thinking level',
        'Requirements review model',
        'Requirements review thinking level',
      ]) {
        await expect(shown(select(page, name)), `${name} should show ${NOT_AVAILABLE}`)
          .toHaveText(NOT_AVAILABLE);
      }
      await expect(page.getByRole('button', { name: 'Save settings', exact: true })).toBeDisabled();
      await expect(page.locator('body')).not.toContainText('(unavailable)');
    });
});
