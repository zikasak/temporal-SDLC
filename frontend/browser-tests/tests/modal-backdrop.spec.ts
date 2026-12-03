import type { Locator, Page } from '@playwright/test';
import { test, expect, fixture, settle } from './support';

const ENTRY = '/?mode=requirements&session_id=requirements-session-7d3e9a1c5b8f4e2a9d6c0b1f3e5a7c9d';

// A spot of the backdrop around the panel: its top left corner, which the panel, laid
// out inside the full-screen overlay, leaves free.
const BACKDROP_SPOT = { x: 3, y: 3 };
// A spot of the narrowmouse window outside the Details dialog's box: the window's top left
// corner, which the modal dialog's backdrop covers.
const WINDOW_CORNER = { x: 2, y: 2 };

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

type Point = { x: number; y: number };

/** The window point at `offset` within the element of `locator`, or at its centre. */
async function pointOf(locator: Locator, offset?: Point): Promise<Point> {
  const box = await locator.boundingBox();
  if (!box) throw new Error('the element has no box to press on');
  return offset
    ? { x: box.x + offset.x, y: box.y + offset.y }
    : { x: box.x + box.width / 2, y: box.y + box.height / 2 };
}

/** Dispatch one pointer event of `pointerType` on the element of `locator`, at the window
 * point `at`, as the browser does for that input. */
async function pointer(locator: Locator, type: 'pointerdown' | 'pointerup',
  pointerType: string, at: Point): Promise<void> {
  await locator.dispatchEvent(type, {
    pointerType, pointerId: 7, isPrimary: true, button: 0,
    buttons: type === 'pointerdown' ? 1 : 0, bubbles: true, cancelable: true, composed: true,
    clientX: at.x, clientY: at.y, screenX: at.x, screenY: at.y,
  });
}

/** Dispatch the click the browser reports on the element of `locator` for a release at `at`. */
async function clickEvent(locator: Locator, at: Point): Promise<void> {
  await locator.dispatchEvent('click', {
    button: 0, buttons: 0, detail: 1, bubbles: true, cancelable: true, composed: true,
    clientX: at.x, clientY: at.y, screenX: at.x, screenY: at.y,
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
      const inside = await pointOf(input);
      const outside = await pointOf(backdrop, BACKDROP_SPOT);

      for (const pointerType of ['touch', 'pen', 'mouse']) {
        // Starts inside the panel and ends on the backdrop: the browser then reports the
        // click on the backdrop, the nearest element both ends share, at the release point.
        await pointer(input, 'pointerdown', pointerType, inside);
        await pointer(backdrop, 'pointerup', pointerType, outside);
        await clickEvent(backdrop, outside);
        await settle(page);
        await expect(panel, `a ${pointerType} press from the panel to the backdrop closed it`)
          .toBeVisible();

        // Starts on the backdrop and ends inside the panel.
        await pointer(backdrop, 'pointerdown', pointerType, outside);
        await pointer(input, 'pointerup', pointerType, inside);
        await clickEvent(backdrop, inside);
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
  test('stays open when a mouse press inside it ends on its backdrop',
    { tag: ['@narrowmouse'] }, async ({ page }) => {
      // requirement: FR-277
      await fixture(page, 'getAuthMe');
      await fixture(page, 'getWorkflows');
      await fixture(page, 'getRequirementsSessionsBySessionId');
      await page.goto(`${ENTRY}#narrow-mouse`);
      await page.getByRole('button', { name: 'Details', exact: true }).click();
      const details = page.getByRole('dialog', { name: 'Details', exact: true });
      const kind = page.getByRole('combobox', { name: 'Task kind', exact: true });
      await expect(details).toBeVisible();
      await expect(kind).toBeVisible();

      // Press on the Task kind selector and release over the backdrop, outside the dialog.
      await kind.hover();
      await page.mouse.down();
      await page.mouse.move(WINDOW_CORNER.x, WINDOW_CORNER.y, { steps: 5 });
      await page.mouse.up();
      await settle(page);
      await expect(details, 'a press that started inside the dialog and ended on its backdrop closed it')
        .toBeVisible();
      await expect(kind).toBeVisible();
    });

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

      // Press on the dialog's backdrop, outside its box, and release over the Task kind selector.
      await page.mouse.move(WINDOW_CORNER.x, WINDOW_CORNER.y);
      await page.mouse.down();
      await kind.hover();
      await page.mouse.up();
      await settle(page);
      await expect(details, 'a press that started on the backdrop and ended inside closed the dialog')
        .toBeVisible();
      await expect(kind).toBeVisible();

      // The spot pressed is the backdrop: a full click there closes the dialog.
      await page.mouse.click(WINDOW_CORNER.x, WINDOW_CORNER.y);
      await expect(details).toBeHidden({ timeout: 5000 });
    });
});
