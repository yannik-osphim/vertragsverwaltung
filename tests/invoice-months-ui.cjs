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
    async function checkLayout(name) {
      assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), name);
      console.log(name, await page.locator('.compact-table-scroll').evaluateAll(elements =>
        elements.map(el => [el.clientWidth, el.scrollWidth])));
      await page.screenshot({path: path.join(os.tmpdir(), 'osphim-review-' + name + '.png')});
    }
    await checkLayout('dashboard');
    for (const route of ['billing', 'licenses', 'contracts']) {
      await page.goto(base + '/' + route);
      await checkLayout(route);
    }
    await page.goto(base + '/licenses/new');
    const end = page.locator('[name="end_date"]');
    assert.equal(await end.getAttribute('type'), 'month');
    await end.fill('2028-02');
    assert.match(await page.locator('#license-end-preview').textContent(), /29\.02\.2028/);
    await checkLayout('license-form');
    await page.goto(base + '/invoices/1');
    const row = page.locator('[data-invoice-line]').first();
    const comment = row.locator('[name="line_comments"]');
    if (!(await comment.isVisible())) await row.locator('.invoice-comment summary').click();
    await comment.fill('Sonderaufwand im April');
    await row.locator('[data-line-discount-unit]').selectOption('percent');
    const kind = row.locator('[data-line-discount-kind]');
    const value = row.locator('[data-line-discount-value]');
    await kind.selectOption('discount');
    await value.fill('-10.5');
    assert(await value.evaluate(el => !el.validity.valid));
    await value.fill('10.5');
    assert.match(await row.locator('[data-line-discount-amount]').textContent(), /-105,00/);
    assert.match(await page.locator('[data-invoice-discount]').textContent(), /-105,00/);
    await kind.selectOption('surcharge');
    assert.match(await page.locator('[data-invoice-discount]').textContent(), /\+105,00/);
    assert.match(await row.locator('[data-line-net]').textContent(), /1\.105,00/);
    assert.match(await row.locator('[data-line-discount-amount]').textContent(), /\+105,00/);
    assert.match(await page.locator('[data-invoice-net]').textContent(), /12\.105,00/);
    await row.scrollIntoViewIfNeeded();
    await checkLayout('invoice');
    assert(await page.locator('[data-invoice-discount-form] .compact-table-scroll').evaluate(el => el.scrollWidth <= el.clientWidth + 1));
    const search = page.locator('[data-invoice-discount-form] input[type="search"]');
    await search.fill('Arbeitspaket 07');
    assert.equal(await page.locator('[data-invoice-line]:visible').count(), 1);
    await search.fill('Sonderaufwand');
    assert.equal(await page.locator('[data-invoice-line]:visible').count(), 1);
    await Promise.all([page.waitForResponse(r => r.url().endsWith('/line-discounts') && r.status() === 303),
      page.getByRole('button', { name: 'Anpassungen speichern' }).click()]);
    await page.waitForLoadState('domcontentloaded');
    await page.goto(base + '/invoices/1/positions/edit');
    assert.equal(await comment.inputValue(), 'Sonderaufwand im April');
    assert.equal(await value.inputValue(), '10.5');
    assert.equal(await kind.inputValue(), 'surcharge');
    await row.locator('[data-line-discount-unit]').selectOption('absolute');
    await row.locator('[data-line-discount-value]').fill('50,55');
    assert.match(await row.locator('[data-line-net]').textContent(), /1\.050,55/);
    await checkLayout('edit');
    await page.locator('.user-menu summary').click();
    await page.locator('[data-theme-toggle]').click();
    await page.keyboard.press('Escape');
    await page.setViewportSize({width: 390, height: 844});
    await row.locator('.invoice-adjustment').scrollIntoViewIfNeeded();
    await checkLayout('edit-mobile');
    await page.setViewportSize({width: 320, height: 780});
    await checkLayout('edit-narrow');
    await page.setViewportSize({width: 390, height: 844});
    await kind.selectOption('discount');
    assert.match(await row.locator('[data-line-net]').textContent(), /949,45/);
    assert.match(await row.locator('[data-line-discount-amount]').textContent(), /-50,55/);
    await page.goto(base + '/invoices/1');
    await row.scrollIntoViewIfNeeded();
    await checkLayout('invoice-mobile');
    await page.goto(base + '/licenses/new');
    await checkLayout('license-mobile');
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
