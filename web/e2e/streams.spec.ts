import type { Page } from '@playwright/test';
import { streamList, type Stream } from '../src/streams/contract';
import { expect, openApp, rows, test } from './fixtures';

async function storedStreams(page: Page): Promise<readonly Stream[]> {
  const body = await page.evaluate(async () => {
    const send = (window as unknown as { __msjMockFetch: (url: string, init: RequestInit) => Promise<Response> })
      .__msjMockFetch;
    const response = await send('/api/v1/streams', { method: 'GET' });
    if (!response.ok) throw new Error(`Read mock streams failed with HTTP ${response.status}`);
    return response.text();
  });
  return streamList(JSON.parse(body) as unknown, 'streams').streams;
}

async function createStream(page: Page, title: string): Promise<Stream> {
  await page.getByTestId('nav-streams').click();
  await page.getByTestId('new-stream').click();
  await page.getByTestId('stream-name').fill(title);
  await page.getByTestId('stream-objective').fill(`Complete ${title}`);
  await page.getByTestId('stream-save').click();
  await expect(page.getByTestId('stream-save')).toBeHidden();
  const stream = (await storedStreams(page)).find((candidate) => candidate.title === title);
  expect(stream).toBeDefined();
  return stream!;
}

test.describe('stream evidence', () => {
  test('links an existing entry to multiple objectives and removes one link independently', async ({ page }) => {
    await openApp(page);
    const first = await createStream(page, 'Release readiness');
    await page.getByTestId('all-streams').click();
    const second = await createStream(page, 'Service ownership');
    await page.getByTestId('nav-entries').click();
    const entryId = await rows(page).first().getAttribute('data-row-id');
    expect(entryId).not.toBeNull();
    await rows(page).first().click();
    await page.getByTestId('entry-link-stream').click();
    const dialog = page.getByTestId('entry-stream-dialog');
    await dialog.getByTestId('entry-stream-select').selectOption(first.id);
    await dialog.getByTestId('entry-stream-note').fill('Validated the release procedure.');
    await dialog.getByRole('button', { name: 'Save link', exact: true }).click();
    await expect(dialog.getByTestId('entry-stream-select')).toHaveValue('');
    await dialog.getByTestId('entry-stream-select').selectOption(second.id);
    await dialog.getByTestId('entry-stream-note').fill('Documented ownership handoff.');
    await dialog.getByRole('button', { name: 'Save link', exact: true }).click();
    await expect
      .poll(
        async () =>
          (await storedStreams(page)).filter((stream) => stream.links.some((link) => link.entry_id === entryId))
            .length,
      )
      .toBe(2);
    await dialog.getByRole('button', { name: 'Done', exact: true }).click();
    await page.getByTestId('entry-link-stream').click();
    await dialog.getByTestId('entry-stream-select').selectOption(first.id);
    await expect(dialog.getByTestId('entry-stream-note')).toHaveValue('Validated the release procedure.');
    await dialog.getByRole('button', { name: 'Unlink', exact: true }).first().click();
    await expect
      .poll(
        async () =>
          (await storedStreams(page)).filter((stream) => stream.links.some((link) => link.entry_id === entryId))
            .length,
      )
      .toBe(1);
    expect((await storedStreams(page)).flatMap((stream) => stream.links)[0]?.entry_id).toBe(entryId);
  });

  test('saves a new entry once before linking it and retains the note through Escape', async ({ page }) => {
    await openApp(page);
    const stream = await createStream(page, 'Prepare the handoff');
    await page.getByTestId('nav-entries').click();
    const ids = async (): Promise<(string | null)[]> =>
      rows(page).evaluateAll((elements) => elements.map((row) => row.getAttribute('data-row-id')));
    await expect(rows(page).first()).toBeVisible();
    const before = await ids();
    await page.getByTestId('new-entry').click();
    await page
      .getByTestId('entry-text-input')
      .fill('Finished the service inventory and captured the remaining ownership questions.');
    await page.getByTestId('entry-link-after-save').check();
    await page.getByTestId('entry-submit').click();
    const dialog = page.getByTestId('entry-stream-dialog');
    await expect(dialog).toBeVisible();
    await dialog.getByTestId('entry-stream-select').selectOption(stream.id);
    await dialog.getByTestId('entry-stream-note').fill('Inventory ready for review.');
    await page.keyboard.press('Escape');
    await expect(dialog).toBeVisible();
    await expect(dialog.getByTestId('entry-stream-note')).toHaveValue('Inventory ready for review.');
    await dialog.getByRole('button', { name: 'Save link', exact: true }).click();
    await expect.poll(async () => (await storedStreams(page))[0]?.links.length).toBe(1);
    await dialog.getByRole('button', { name: 'Done', exact: true }).click();
    await expect.poll(() => rows(page).count()).toBe(before.length + 1);
    const entryId = (await ids()).find((id) => !before.includes(id));
    expect(entryId).toBeTruthy();
    expect((await storedStreams(page))[0]?.links[0]).toEqual({
      entry_id: entryId,
      note: 'Inventory ready for review.',
    });
  });

  test('a concurrent stream update preserves the progress note and can be reloaded', async ({ page }) => {
    await openApp(page);
    const stream = await createStream(page, 'Coordinate delivery');
    await page.getByTestId('nav-entries').click();
    await rows(page).first().click();
    const entryId = await page.locator('.entry-sheet').getAttribute('data-entry-id');
    await page.getByTestId('entry-link-stream').click();
    const dialog = page.getByTestId('entry-stream-dialog');
    await dialog.getByTestId('entry-stream-select').selectOption(stream.id);
    await dialog.getByTestId('entry-stream-note').fill('Confirmed the next dependency.');
    await page.evaluate(async (current) => {
      const send = (window as unknown as { __msjMockFetch: (url: string, init: RequestInit) => Promise<Response> })
        .__msjMockFetch;
      const response = await send(`/api/v1/streams/${current.id}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json', 'X-MSJ-CSRF': '1' },
        body: JSON.stringify({
          ...current,
          objective: 'Coordinate delivery with the revised acceptance criteria',
        }),
      });
      if (!response.ok) throw new Error(`Concurrent stream save failed with HTTP ${response.status}`);
    }, stream);
    await dialog.getByRole('button', { name: 'Save link', exact: true }).click();
    await expect(dialog.getByTestId('error-notice')).toBeVisible();
    await expect(dialog.getByTestId('entry-stream-note')).toHaveValue('Confirmed the next dependency.');
    expect((await storedStreams(page))[0]?.links).toEqual([]);
    await dialog.getByRole('button', { name: 'Try again', exact: true }).click();
    await expect(dialog.getByTestId('error-notice')).toBeHidden();
    await dialog.getByRole('button', { name: 'Save link', exact: true }).click();
    await expect.poll(async () => (await storedStreams(page))[0]?.links[0]?.entry_id).toBe(entryId);
    expect((await storedStreams(page))[0]?.objective).toBe(
      'Coordinate delivery with the revised acceptance criteria',
    );
  });
});

test('requires child completion and keeps check-ins out of unavailable days', async ({ page }) => {
  await openApp(page);
  const by = (id: string) => page.getByTestId(id);
  const parent = await createStream(page, 'Launch event');
  const save = async (): Promise<void> => {
    await by('stream-save').click();
    await expect(by('stream-dialog')).toBeHidden();
  };
  await by('add-item').click();
  await by('item-text').fill('Confirm venue');
  await save();
  await by('new-child').click();
  await by('stream-name').fill('Get permission');
  await by('stream-objective').fill('Receive written consent');
  await save();
  const child = (await storedStreams(page)).find((s) => s.parent_id === parent.id);
  expect(child?.parent_item_id).toBe((await storedStreams(page))[0]?.items[0]?.id);
  await by('parent-stream').click();
  await by('stream-step').click();
  await expect(by('item-done')).toBeDisabled();
  await by('stream-dialog').getByRole('button', { name: 'Cancel' }).click();
  await by('child-stream').click();
  await by('edit-stream').click();
  await by('stream-complete').check();
  await save();
  await by('parent-stream').click();
  await by('stream-step').click();
  await by('item-done').check();
  await save();
  await by('tab-daily').click();
  await by('add-daily').click();
  await by('item-text').fill('How many people are attending?');
  await save();
  await expect(by('daily-prompt')).toBeVisible();
  await by('edit-stream').click();
  await by('add-break').click();
  await save();
  await expect(by('daily-prompt')).toBeHidden();
  await by('edit-stream').click();
  await by('stream-dialog').locator('.stream-dates button').click();
  await save();
  await by('answer-now').click();
  await by('daily-answer').fill('Four confirmed');
  await save();
  await expect(by('daily-prompt')).toBeHidden();
  const saved = (await storedStreams(page)).find((s) => s.id === parent.id);
  expect(saved?.items.find((i) => i.kind === 'step')?.done).toBe(true);
  expect(saved?.items.find((i) => i.kind === 'daily')?.answers[0]?.text).toBe('Four confirmed');
});

test('suggestions require review and urgent risks retain feasibility ratings', async ({ page }) => {
  await openApp(page);
  const by = (id: string) => page.getByTestId(id);
  await createStream(page, 'Open the library');
  await by('review-stream').click();
  await by('review-fresh').click();
  await by('review-risk').click();
  expect((await storedStreams(page))[0]?.items).toHaveLength(0);
  await by('urgency').selectOption('5');
  await by('feasibility').selectOption('1');
  await by('effectiveness').selectOption('5');
  await by('stream-save').click();
  await expect(by('item-risk')).toBeVisible();
  const risk = (await storedStreams(page))[0]?.items[0];
  expect(risk).toMatchObject({ kind: 'risk', urgency: 5, feasibility: 1, effectiveness: 5 });
  expect(risk?.mitigation).toBeTruthy();
});
