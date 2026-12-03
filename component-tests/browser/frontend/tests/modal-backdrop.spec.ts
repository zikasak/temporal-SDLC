import type { Locator, Page } from '@playwright/test';
import { test, expect, fixture, settle } from './support';

const ENTRY = '/?mode=requirements&session_id=requirements-session-7d3e9a1c5b8f4e2a9d6c0b1f3e5a7c9d';

// A spot of the backdrop around the panel: its top left corner, which the panel, laid
// out inside the full-screen overlay, leaves free.
const BACKDROP_SPOT = { x: 3, y: 3 };
// A spot of the Details dialog's own element, at its edge, outside its body.
const DIALOG_EDGE = { x: 1, y: 1 };

/** Open the requirements session's flow panel at the page `hash` of the contract. */
async function openPanel(page: Page, hash: string): Promise<Locator> {
  await fixture(page, 'getAuthMe');
  await fixture(page, 'getWorkflows');
  await fixture(page, 'getRequirementsSessionsBySessionId');
  await page.goto(`${ENTRY}#${hash}`);
  const panel = page.getByRole('dialog', { name: 'Requirements interview', exact: true });
  await expect(panel).toBeVisible();
  await expect(page.getByTestId('flow-panel-backdrop')).toBeVisible();
  return panel;
}

/** Dispatch one pointer event of `pointerType` on the element of `locator`, as the
 * browser does for that input. */
async function pointer(locator: Locator, type: 'pointerdown' | 'pointerup',
  pointerType: string): Promise<void> {
  await locator.dispatchEvent(type, {
    pointerType, pointerId: 7, isPrimary: true, button: 0,
    buttons: type === 'pointerdown' ? 1 : 0, bubbles: true, cancelable: true, composed: true,
  });
}

test.describe('a flow panel and its backdrop', () => {
  test('stays open when a mouse press inside ends on the backdrop, and a full backdrop click closes it',
    { tag: ['@desktop'] }, async ({ page }) => {
      // requirement: FR-277, FR-279
      const panel = await openPanel(page, 'backdrop');
      const backdrop = page.getByTestId('flow-panel-backdrop');
      const input = page.getByRole('textbox', { name: 'Message', exact: true });
      await expect(input).toBeVisible();

      // Press on the Message input and release the button over the backdrop.
      await input.hover();
      await page.mouse.down();
      await backdrop.hover({ position: BACKDROP_SPOT });
      await page.mouse.up();
      await settle(page);
      await expect(panel, 'a press that started inside the panel closed it').toBeVisible();
      await expect(input).toBeVisible();

      // A press that both starts and ends on the backdrop still closes the panel.
      await backdrop.click({ position: BACKDROP_SPOT });
      await expect(panel).toBeHidden({ timeout: 5000 });
    });

  test('applies the same backdrop rules to touch, pen and mouse pointers',
    { tag: ['@desktop', '@tablet'] }, async ({ page }) => {
      // requirement: FR-280
      const panel = await openPanel(page, 'backdrop');
      const backdrop = page.getByTestId('flow-panel-backdrop');
      const input = page.getByRole('textbox', { name: 'Message', exact: true });
      await expect(input).toBeVisible();

      for (const pointerType of ['touch', 'pen', 'mouse']) {
        // Starts inside the panel and ends on the backdrop: the browser then reports the
        // click on the backdrop, the nearest element both ends share.
        await pointer(input, 'pointerdown', pointerType);
        await pointer(backdrop, 'pointerup', pointerType);
        await backdrop.dispatchEvent('click');
        await settle(page);
        await expect(panel, `a ${pointerType} press from the panel to the backdrop closed it`)
          .toBeVisible();

        // Starts on the backdrop and ends inside the panel.
        await pointer(backdrop, 'pointerdown', pointerType);
        await pointer(input, 'pointerup', pointerType);
        await backdrop.dispatchEvent('click');
        await settle(page);
        await expect(panel, `a ${pointerType} press from the backdrop to the panel closed it`)
          .toBeVisible();
      }

      // A real tap (tablet) or click (desktop) that starts and ends on the backdrop closes it.
      if (test.info().project.use.hasTouch) {
        await backdrop.tap({ position: BACKDROP_SPOT });
      } else {
        await backdrop.click({ position: BACKDROP_SPOT });
      }
      await expect(panel).toBeHidden({ timeout: 5000 });
    });
});

test.describe('the session Details dialog and its backdrop', () => {
  test('stays open when a mouse press on its backdrop ends inside it',
    { tag: ['@narrowmouse'] }, async ({ page }) => {
      // requirement: FR-278
      await fixture(page, 'getAuthMe');
      await fixture(page, 'getWorkflows');
      await fixture(page, 'getRequirementsSessionsBySessionId');
      await page.goto(`${ENTRY}#narrow-mouse`);
      const open = page.getByRole('button', { name: 'Details', exact: true });
      await open.click();
      const details = page.getByRole('dialog', { name: 'Details', exact: true });
      const kind = page.getByRole('combobox', { name: 'Task kind', exact: true });
      await expect(details).toBeVisible();
      await expect(kind).toBeVisible();

      // Press on the dialog's backdrop, at its edge, and release over the Task kind selector.
      await details.hover({ position: DIALOG_EDGE });
      await page.mouse.down();
      await kind.hover();
      await page.mouse.up();
      await settle(page);
      await expect(details, 'a press that started on the backdrop and ended inside closed the dialog')
        .toBeVisible();
      await expect(kind).toBeVisible();

      // The spot pressed is the backdrop: a full click there closes the dialog.
      await details.click({ position: DIALOG_EDGE });
      await expect(details).toBeHidden({ timeout: 5000 });
    });
});
