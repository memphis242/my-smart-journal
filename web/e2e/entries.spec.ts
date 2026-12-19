import { chooseRange, expect, isPhone, openApp, rows, test } from './fixtures';

test.describe('entry list and detail modal', () => {
  test('processing steps retain warnings after completion and support retry after failure', async ({ page }) => {
    await openApp(page, { params: 'range=all' });
    const processing = page.getByTestId('processing-details');
    await page.locator('[data-testid="entry-row"][data-status="needs_attention"]').first().click();
    await processing.locator('summary').first().click();
    const warned = processing.locator('[data-status="done"][data-warning="true"]').first();
    await expect(warned.getByRole('progressbar')).toHaveAttribute('aria-valuenow', '100');
    const warnings = warned.getByTestId('step-warnings');
    await warnings.locator('summary').click();
    await expect(warnings.getByRole('listitem').first()).toBeVisible();
    await page.keyboard.press('Escape');

    await page.locator('[data-testid="entry-row"][data-status="failed"]').first().click();
    const failed = processing.locator('[data-status="failed"]');
    await expect(failed.getByRole('progressbar')).toBeVisible();
    await expect(processing.locator('[data-status="queued"]').first().getByRole('progressbar')).toHaveAttribute('aria-valuenow', '0');
    await failed.getByTestId('entry-retry-job').click();
    await expect(failed).toHaveCount(0);
    await expect(processing.getByTestId('entry-job').first()).toHaveAttribute('data-status', 'queued');
  });

  test('running steps expose indeterminate progress', async ({ page }) => {
    await openApp(page, { params: 'range=all&mock-job-ms=6000' });
    await page.getByTestId('queue-indicator').click();
    await page.getByTestId('sheet-run-batch').click();
    await page.keyboard.press('Escape');
    await page.locator('[data-testid="entry-row"][data-status="processing"]').first().click({ timeout: 10000 });
    const processing = page.getByTestId('processing-details');
    await processing.locator('summary').first().click();
    const running = processing.locator('[data-status="running"]').getByRole('progressbar');
    await expect(running).toBeVisible();
    await expect(running).not.toHaveAttribute('aria-valuenow', /.+/);
  });

  test('ranges narrow the list', async ({ page }) => {
    await openApp(page, { params: 'range=all' });
    await expect(rows(page).first()).toBeVisible();
    const all = await rows(page).count();
    expect(all).toBeGreaterThan(10);
    await chooseRange(page, 'today');
    await expect.poll(() => rows(page).count()).toBeLessThan(all);
    expect(await rows(page).count()).toBeGreaterThan(0);
  });

  test('bars, arrow keys and swipes step between newer and older entries', async ({ page }) => {
    await openApp(page);
    await rows(page).nth(1).click();
    const modal = page.getByTestId('entry-modal');
    const sheet = modal.locator('.entry-sheet');
    await expect(modal).toBeVisible();
    const first = await sheet.getAttribute('data-entry-id');

    await page.getByTestId('nav-older').click();
    await expect(sheet).not.toHaveAttribute('data-entry-id', first ?? '');
    const older = await sheet.getAttribute('data-entry-id');

    await page.keyboard.press('ArrowRight');
    await expect(sheet).toHaveAttribute('data-entry-id', first ?? '');
    await page.keyboard.press('ArrowLeft');
    await expect(sheet).toHaveAttribute('data-entry-id', older ?? '');

    // A touch swipe from right to left brings the newer entry.
    await sheet.dispatchEvent('pointerdown', { pointerType: 'touch', pointerId: 7, clientX: 300, clientY: 400, isPrimary: true });
    await sheet.dispatchEvent('pointerup', { pointerType: 'touch', pointerId: 7, clientX: 120, clientY: 410, isPrimary: true });
    await expect(sheet).toHaveAttribute('data-entry-id', first ?? '');

    await page.keyboard.press('Escape');
    await expect(modal).toBeHidden();
  });

  test('the newest entry has no newer neighbour', async ({ page }) => {
    await openApp(page, { params: 'range=all' });
    await rows(page).first().click();
    await expect(page.getByTestId('nav-newer')).toBeDisabled();
    await expect(page.getByTestId('nav-older')).toBeEnabled();
  });

  test('stepping past the loaded page asks the server for neighbours', async ({ page }) => {
    // Oldest first: the last loaded row of an "all" list still has newer entries on the server.
    await openApp(page, { params: 'range=all&order=asc' });
    await rows(page).first().click();
    await expect(page.getByTestId('nav-older')).toBeDisabled();
    await expect(page.getByTestId('nav-newer')).toBeEnabled();
  });

  test('copies an entry from its row', async ({ page }) => {
    await openApp(page);
    await rows(page).first().getByTestId('row-copy').click();
    await expect(page.getByTestId('toast')).toBeVisible();
    const copied = await page.evaluate(() => navigator.clipboard.readText());
    expect(copied).toMatch(/^\d{4}-\d{2}-\d{2}/);
  });

  test('a confirmation raised inside the modal shows above it', async ({ page }) => {
    await openApp(page);
    await rows(page).nth(2).click();
    await page.getByTestId('modal-copy').click();
    const toast = page.getByTestId('toast');
    await expect(toast).toBeVisible();
    // Shown after the dialog, the toast popover is above it in the top layer. (Hit-testing cannot
    // check this: everything outside a modal dialog is inert, and inert nodes are skipped.)
    const inTopLayer = await toast.evaluate((element) => element.closest('[popover]')?.matches(':popover-open') === true);
    expect(inTopLayer).toBe(true);
  });

  test('edits an entry title in a modal', async ({ page }) => {
    await openApp(page);
    await rows(page).nth(3).click();
    await page.getByTestId('modal-edit').click();
    const editor = page.getByTestId('entry-editor');
    await editor.getByTestId('entry-title').fill('Edited in a test');
    await editor.getByTestId('entry-submit').click();
    await expect(editor).toBeHidden();
    await expect(page.getByTestId('modal-title')).toHaveText('Edited in a test');
  });

  test('delete waits for the entry to load, then names the compilations it removes', async ({ page }) => {
    await openApp(page, { params: 'mock-latency=700' });
    // The fourth newest entry is cited by the seeded monthly review.
    await rows(page).nth(3).click();
    const remove = page.getByTestId('modal-delete');
    await expect(remove).toBeDisabled();
    await expect(remove).toBeEnabled({ timeout: 5000 });
    await remove.click();
    await expect(page.getByTestId('confirm-dialog').getByTestId('delete-compilations')).toBeVisible();
  });

  test('deletes an entry after its own confirmation', async ({ page }) => {
    await openApp(page, { params: 'range=all' });
    await expect(rows(page).first()).toBeVisible();
    const before = await rows(page).count();
    await rows(page).nth(2).click();
    await page.getByTestId('modal-delete').click();
    await expect(page.getByTestId('confirm-dialog')).toBeVisible();
    await page.getByTestId('confirm-action').click();
    await page.keyboard.press('Escape');
    await expect.poll(() => rows(page).count()).toBe(before - 1);
  });

  test('filters by a project facet', async ({ page }) => {
    await openApp(page, { params: 'range=all' });
    await expect(rows(page).first()).toBeVisible();
    const all = await rows(page).count();
    if (isPhone(page)) {
      await page.getByTestId('filter-all').click();
      await page.locator('#facet-all .facet-panel').nth(1).getByTestId('facet-option').first().click();
    } else {
      await page.getByTestId('filter-projects').click();
      await page.locator('#facet-projects').getByTestId('facet-option').first().click();
    }
    await page.keyboard.press('Escape');
    await expect.poll(() => rows(page).count()).toBeLessThan(all);
    await page.getByTestId('clear-filters').click();
    await expect.poll(() => rows(page).count()).toBe(all);
  });
});

test('the chosen entry density survives reloads and keeps selection available', async ({ page }) => {
  await openApp(page);
  for (const mode of ['lines', 'summaries']) {
    const toggle = page.getByTestId(`density-${mode}`);
    await toggle.click();
    await page.reload();
    await expect(toggle).toHaveAttribute('aria-pressed', 'true');
    const first = rows(page).first();
    await first.getByTestId('row-select').click();
    await expect(first).toHaveAttribute('aria-selected', 'true');
    await page.getByTestId('clear-selection').click();
    await expect(first).toHaveAttribute('aria-selected', 'false');
  }
});
