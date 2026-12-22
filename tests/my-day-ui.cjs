// Only run against the disposable --all-tables preview.
const assert = require('node:assert/strict');
const path = require('node:path');
const os = require('node:os');
const { chromium } = require('playwright');

(async () => {
  const base = process.env.API_TEST_BASE_URL;
  assert(/^http:\/\/127\.0\.0\.1:\d+$/.test(base));
  const browser = await chromium.launch({ headless: true, channel: process.env.PLAYWRIGHT_CHANNEL });
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 980 } });
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.route('https://cdn.jsdelivr.net/**', route => route.abort());
    await page.goto(base + '/login');
    await page.locator('[name="username"]').fill('admin');
    await page.locator('[name="password"]').fill('preview-testing-only');
    await Promise.all([page.waitForURL(base + '/'), page.locator('button[type="submit"]').click()]);
    page.setDefaultTimeout(5000);
    async function checkLayout(name) {
      assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), name);
      assert.equal(await page.locator('.day-panel:visible').count(), 3);
      await page.screenshot({path: path.join(os.tmpdir(), 'osphim-review-' + name + '.png')});
      assert(await page.locator('dialog[open], .day-panel .compact-table-scroll').evaluateAll(nodes =>
        nodes.every(el => el.scrollWidth <= el.clientWidth + 1)), name);
    }
    await page.emulateMedia({ colorScheme: 'dark' });
    await page.setViewportSize({width: 1280, height: 780});
    await checkLayout('day-review');
    const bulk = page.locator('#day-approvals');
    const entries = page.locator('[name=entry_ids]');
    const groupCheck = page.locator('[data-group-check]').first();
    assert(!(await bulk.isVisible()));
    await entries.first().check();
    assert(await groupCheck.evaluate(input => input.indeterminate));
    await entries.nth(1).check();
    assert.match(await bulk.locator('output').innerText(), /2 ausgewählt/);
    await checkLayout('day-bulk');
    await groupCheck.check();
    assert.equal(await page.locator('[name=entry_ids]:checked').count(), await entries.count());
    await bulk.locator('[data-clear-entries]').click();
    assert.equal(await page.locator('[name=entry_ids]:checked').count(), 0);
    const active = page.locator('.day-step[aria-current]');
    assert.match(await active.innerText(), /Stunden freigeben/);
    await page.locator('[aria-controls="day-abrechnung"]').click();
    await checkLayout('day-billing');
    assert(await page.locator('#day-abrechnung a.day-reference[href="/billing?contract_id=1"]').isVisible());
    const bill = page.locator('#bill-1');
    const finish = page.locator('#finish-1');
    const picker = page.locator('#pick-1');
    const pickButton = page.locator('#bill-row-1 .day-picker-toggle');
    const rowTotal = page.locator('#bill-row-1 [data-selected-total]');
    async function checkSubtotals() {
      const positions = await page.locator('#day-abrechnung [form="billing-form-1"]:checked').evaluateAll(
        lines => lines.map(line => [line.dataset.kind, Number(line.dataset.cents)]));
      const money = new Intl.NumberFormat('de-DE', {style: 'currency', currency: 'EUR', currencyDisplay: 'code'});
      const expected = new Map();
      for (const [kind, cents] of positions) expected.set(kind, (expected.get(kind) || 0) + cents);
      for (const cell of await page.locator('#bill-row-1 [data-kind-total]').all()) {
        const kind = await cell.getAttribute('data-kind-total');
        assert.equal(await cell.textContent(), money.format((expected.get(kind) || 0) / 100), kind);
        expected.delete(kind);
      }
      assert.equal(expected.size, 0);
      assert.equal(await rowTotal.textContent(), money.format(positions.reduce((sum, [, cents]) => sum + cents, 0) / 100));
    }
    await checkSubtotals();
    const full = await rowTotal.innerText();
    await pickButton.click();
    assert(await picker.isVisible());
    const pickLines = picker.locator('[name=selected_line_keys]');
    await pickLines.first().uncheck();
    assert.notEqual(await rowTotal.innerText(), full);
    await checkSubtotals();
    await checkLayout('day-picker');
    await picker.getByText('Fertig').click();
    assert(!(await picker.isVisible()));
    await page.locator('[data-dialog="bill-1"]').click();
    assert(!(await bill.locator('[name=selected_line_keys]').first().isChecked()));
    await bill.locator('[data-close]').click();
    await pickButton.click();
    await picker.locator('[data-all-lines]').check();
    assert.equal(await rowTotal.innerText(), full);
    const service = picker.locator('[data-kind=service]').first();
    const parentKey = await service.inputValue();
    await service.uncheck();
    const travel = picker.locator('[data-parent-key="' + parentKey + '"]').first();
    assert(await travel.isDisabled());
    await checkSubtotals();
    await service.check();
    assert(await travel.isChecked());
    await checkSubtotals();
    await travel.uncheck();
    await service.uncheck();
    await service.check();
    assert(!(await travel.isChecked()));
    await picker.locator('[data-all-lines]').check();
    await page.keyboard.press('Escape');
    await page.locator('[data-dialog="bill-1"]').click();
    assert(await bill.isVisible());
    await checkLayout('day-select');
    const toggle = bill.locator('[data-toggle-lines]');
    await toggle.click();
    assert(await bill.locator('[type="submit"]').isDisabled());
    await checkSubtotals();
    await bill.locator('input[type="checkbox"]').first().check();
    assert.match(await bill.locator('output').innerText(), /^1 von/);
    await bill.locator('[data-close]').click();
    assert(!(await bill.isVisible()));
    await page.locator('[aria-controls="day-entwuerfe"]').click();
    assert(await page.locator('#day-entwuerfe td a[href="/invoices/1"]').first().isVisible());
    await page.locator('[data-dialog="finish-1"]').click();
    assert(await finish.isVisible());
    assert(!(await finish.locator('form').evaluate(form => form.checkValidity())));
    await checkLayout('day-finish');
    await page.keyboard.press('Escape');
    await page.emulateMedia({ colorScheme: 'light' });
    await checkLayout('day-drafts');
    await page.reload();
    assert.match(await active.innerText(), /Rechnungen finalisieren/);
    await page.selectOption('#day-contract', '3');
    await page.waitForURL(base + '/?step=entwuerfe&contract_id=3');
    assert(await page.locator('#day-entwuerfe .day-empty').isVisible());
    await page.selectOption('#day-contract', '1');
    await page.waitForURL(base + '/?step=entwuerfe&contract_id=1');
    for (const width of [768, 390, 320]) {
      await page.setViewportSize({ width, height: 850 });
      for (const phase of ['abrechnung', 'entwuerfe', 'freigaben']) {
        await page.locator('[aria-controls="day-' + phase + '"]').click();
        await checkLayout('day-' + width + '-' + phase);
      }
      await pickButton.click();
      await checkLayout('day-picker-' + width);
      const box = await picker.boundingBox();
      assert(box.x >= 0 && box.x + box.width <= width + 1 && box.y >= 0 && box.y + box.height <= 851);
      await page.keyboard.press('Escape');
      for (const id of ['bill-1', 'finish-1']) {
        await page.locator('[data-dialog="' + id + '"]').click();
        await checkLayout('day-' + width + '-' + id);
        await page.keyboard.press('Escape');
      }
    }
    await page.goto(base + '/?step=abrechnung');
    await page.locator('.day-potential').first().click();
    await page.waitForURL(base + '/?step=freigaben&contract_id=1');
    assert.equal(await page.inputValue('#day-contract'), '1');
    assert.match(await active.innerText(), /Stunden freigeben/);
    // Work only on a new draft in the disposable preview, leaving its seeded invoices untouched.
    await page.setViewportSize({width: 1280, height: 780});
    const pending = await entries.count();
    await entries.first().check();
    await entries.nth(1).check();
    await Promise.all([
      page.waitForURL(base + '/?contract_id=1'),
      bulk.getByRole('button', {name: 'Auswahl freigeben'}).click(),
    ]);
    assert.equal(await entries.count(), pending - 2);
    await pickButton.click();
    await picker.locator('[data-all-lines]').uncheck();
    assert.equal(await page.locator('[data-dialog="bill-1"]').getAttribute('aria-disabled'), 'true');
    const key = await pickLines.first().inputValue();
    const excluded = await pickLines.nth(1).inputValue();
    await pickLines.first().check();
    await picker.getByText('Fertig').click();
    await page.locator('[data-dialog="bill-1"]').click();
    assert.match(await bill.locator('output').innerText(), /^1 von/);
    await Promise.all([
      page.waitForURL(/\/invoices\/\d+$/),
      bill.getByRole('button', {name: 'Entwurf erstellen'}).click(),
    ]);
    const invoiceUrl = page.url();
    const invoiceId = invoiceUrl.split('/').pop();
    assert(Number(invoiceId) > 2);
    assert.equal(await page.locator('[data-invoice-line]').count(), 1);
    await page.goto(base + '/');
    assert(!(await bill.locator('[name="selected_line_keys"]').evaluateAll(
      (lines, reservedKey) => lines.some(item => item.value === reservedKey), key)));
    assert(await bill.locator('[name="selected_line_keys"]').evaluateAll(
      (lines, excludedKey) => lines.some(item => item.value === excludedKey), excluded));
    await page.locator('[data-dialog="finish-' + invoiceId + '"]').click();
    const draft = page.locator('#finish-' + invoiceId);
    await draft.locator('[name="datev_invoice_number"]').fill('TEST-' + invoiceId);
    assert(!(await draft.locator('form').evaluate(form => form.checkValidity())));
    await draft.locator('[name="datev_invoice_date"]').fill('2026-12-01');
    await Promise.all([
      page.waitForURL(invoiceUrl),
      draft.getByRole('button', {name: 'Rechnung finalisieren'}).click(),
    ]);
    await page.locator('.status.finalized').waitFor();
    await page.goto(base + '/');
    assert.equal(await page.locator('[data-dialog="finish-' + invoiceId + '"]').count(), 0);
    assert.deepEqual(errors, []);
    console.log('Mein Tag: bulk approval, line picker, stages, contract scope, layout, draft creation, reservation and DATEV finalization OK');
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
