import type { Locator, Page } from '@playwright/test';
import { test, expect, fixture, settle } from './support';

const ENTRY = '/?mode=settings';

const PI_MODEL = {
  id: 'pi-model',
  label: 'Pi Model',
  thinking_levels: ['default', 'high'],
  context_window: 200000,
};

/** The page may refresh the provider lists in the background after it opens (GET
 * /api/settings/providers); answer that with the same lists the settings fixture holds, so
 * that the refresh changes nothing the tests look at. */
async function answerRefresh(page: Page, models: unknown[]): Promise<void> {
  await page.route('**/api/settings/providers', async (route) => {
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ pi: { label: 'Pi', models, error: null, hint: null } }),
    });
  });
}

async function openSettings(page: Page, settingsCase: string | undefined, models: unknown[]): Promise<void> {
  await fixture(page, 'getAuthMe');
  await fixture(page, 'getSettings', settingsCase);
  await fixture(page, 'getSkills');
  await answerRefresh(page, models);
  await page.goto(ENTRY);
  await expect(page.getByRole('combobox', { name: 'Chat model', exact: true })).toBeVisible();
  await settle(page);
}

function select(page: Page, name: string): Locator {
  return page.getByRole('combobox', { name, exact: true });
}

/** The text of the option a select currently shows. */
async function shown(selectLocator: Locator): Promise<string> {
  return selectLocator.evaluate((element) => {
    const options = (element as HTMLSelectElement).selectedOptions;
    return options.length > 0 ? (options[0].textContent ?? '').trim() : '';
  });
}

const NOT_AVAILABLE = /not available/i;

/** Choose the option of `select` that offers the available value `wanted` (matched on its
 * value or its text), never the "Not Available" placeholder. */
async function chooseAvailable(selectLocator: Locator, wanted: RegExp): Promise<void> {
  const value = await selectLocator.evaluate((element, pattern) => {
    const regex = new RegExp(pattern.source, pattern.flags);
    const options = Array.from((element as HTMLSelectElement).options);
    const found = options.find((option) => (
      !/not available/i.test(option.textContent ?? '')
      && (regex.test(option.value) || regex.test(option.textContent ?? ''))));
    return found ? found.value : null;
  }, { source: wanted.source, flags: wanted.flags });
  expect(value, `the select offers an available option matching ${wanted}`).not.toBeNull();
  await selectLocator.selectOption(value as string);
}

const SAVE = { name: 'Save settings', exact: true } as const;

test.describe('selections that the provider lists no longer offer', () => {
  test('show "Not Available" for a model and a thinking level that are not offered',
    { tag: ['@desktop'] }, async ({ page }) => {
      // requirement: FR-305
      await openSettings(page, undefined, [PI_MODEL]);

      // The chat's model "gone-model" is not offered.
      expect(await shown(select(page, 'Chat model'))).toMatch(NOT_AVAILABLE);
      // The requirements review's thinking level "xhigh" is not offered for its model.
      expect(await shown(select(page, 'Requirements review thinking level'))).toMatch(NOT_AVAILABLE);
      // A model that is offered is not marked.
      expect(await shown(select(page, 'Requirements review model'))).not.toMatch(NOT_AVAILABLE);
    });

  test('never use the "(unavailable)" wording on the tab',
    { tag: ['@desktop'] }, async ({ page }) => {
      // requirement: FR-305
      await openSettings(page, undefined, [PI_MODEL]);
      // The selections are not offered, so the tab has to word that somewhere.
      expect(await shown(select(page, 'Chat model'))).toMatch(NOT_AVAILABLE);
      await expect(page.locator('body')).not.toContainText(/\(\s*unavailable\s*\)/i);
    });

  test('block saving until an available value is chosen for each of them',
    { tag: ['@desktop'] }, async ({ page }) => {
      // requirement: FR-306
      await openSettings(page, undefined, [PI_MODEL]);
      const save = page.getByRole('button', SAVE);
      await expect(save).toBeVisible();
      // Saving is blocked because these selections show "Not Available".
      expect(await shown(select(page, 'Chat model'))).toMatch(NOT_AVAILABLE);
      expect(await shown(select(page, 'Requirements review thinking level'))).toMatch(NOT_AVAILABLE);
      await expect(save).toBeDisabled();

      // Fixing the model alone is not enough: the thinking level is still not available.
      await chooseAvailable(select(page, 'Chat model'), /pi-model|pi model/i);
      expect(await shown(select(page, 'Chat model'))).not.toMatch(NOT_AVAILABLE);
      await expect(save).toBeDisabled();

      await chooseAvailable(select(page, 'Requirements review thinking level'), /^\s*high\s*$/i);
      expect(await shown(select(page, 'Requirements review thinking level'))).not.toMatch(NOT_AVAILABLE);
      await expect(save).toBeEnabled();
    });
});

test.describe('a provider with no stored list', () => {
  test('shows "Not Available" for every workflow and blocks saving',
    { tag: ['@desktop'] }, async ({ page }) => {
      // requirement: FR-308
      await openSettings(page, 'empty', []);

      for (const name of [
        'Chat model',
        'Chat thinking level',
        'Requirements review model',
        'Requirements review thinking level',
      ]) {
        expect(await shown(select(page, name)), `${name} shows Not Available`).toMatch(NOT_AVAILABLE);
      }
      await expect(page.getByRole('button', SAVE)).toBeDisabled();
      await expect(page.getByRole('button', { name: 'Refresh provider options', exact: true })).toBeVisible();
    });
});
