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
    page.setDefaultTimeout(5000);
    for (const width of [1440, 1100, 900, 768, 390, 320]) {
      await page.setViewportSize({width, height: 900});
      await checkLayout('home-' + width);
      const nav = page.locator('#primary-nav');
      if (width >= 900) {
        const links = await nav.locator('a').evaluateAll(nodes => nodes.map(n => n.getBoundingClientRect().top));
        assert(Math.max(...links) - Math.min(...links) < 2);
      } else {
        await page.locator('.nav-toggle').click();
        assert(await nav.isVisible());
        await page.keyboard.press('Escape');
        assert(!(await nav.isVisible()));
      }
      await page.locator('.user-menu summary').click();
      assert(await page.locator('.profile-panel').isVisible());
      await page.keyboard.press('Escape');
    }
    await page.setViewportSize({width: 1440, height: 960});
    await page.goto(base + '/contracts/1');
    assert(await page.locator('.contract-timeline').isVisible());
    await checkLayout('contract-overview');
    for (const route of ['/companies/1?tab=licenses', '/contracts/1?tab=licenses', '/licenses']) {
      await page.goto(base + route);
      const overflow = await page.locator('.compact-table-scroll').evaluate(el => el.scrollWidth - el.clientWidth);
      assert(overflow <= 1, route + ' overflow ' + overflow);
      await page.locator('.license-expander').first().click();
      const details = page.locator('.license-detail-row');
      assert.match(await details.textContent(), /Initiale Einzelkosten/);
      await page.locator('.table-filter').fill('Missing-123');
      assert.equal(await details.count(), 0);
      await page.locator('.table-filter').fill('');
      assert(await details.isVisible());
    }
    await checkLayout('license-details');
    const columns = page.getByRole('button', {name:'Spalten', exact:true});
    const save = async action => {
      const [response] = await Promise.all([page.waitForResponse(r => r.url().includes('/preferences/tables/')), action()]);
      assert.equal(response.status(), 200);
    };
    await columns.click();
    await save(() => page.getByRole('checkbox', {name:'DATEV'}).check());
    await page.reload();
    assert(await page.getByRole('columnheader', {name:'DATEV'}).isVisible());
    await columns.click();
    await save(() => page.getByRole('button', {name:'Standardspalten'}).click());
    await page.reload();
    assert(!(await page.getByRole('columnheader', {name:'DATEV'}).isVisible()));
    await page.goto(base + '/billing');
    const group = page.locator('.billing-group[open]').first();
    const text = group.locator('output');
    const values = await group.locator('[name=selected_line_keys]').evaluateAll(list => list.map(line => Number(line.dataset.cents)));
    assert(values.length > 10);
    await group.locator('[name=selected_line_keys]').first().uncheck();
    await group.locator('.table-filter').fill('Missing-123');
    const expected = new Intl.NumberFormat('de-DE',{style:'currency',currency:'EUR'}).format(values.slice(1).reduce((a,b)=>a+b)/100);
    assert((await text.innerText()).replace(/\s/g,'').includes(expected.replace(/\s/g,'')));
    await group.locator('[data-toggle-lines]').click();
    assert(await group.locator('button[type=submit]').isDisabled());
    await group.locator('[data-toggle-lines]').click();
    assert(!(await group.locator('button[type=submit]').isDisabled()));
    await page.goto(base + '/invoices/1');
    const number = page.locator('[name=datev_invoice_number]');
    await number.fill('UI-TEST');
    await number.press('Enter');
    assert(await page.locator('.unsaved-label').first().isVisible());
    await number.fill('');
    assert(!(await page.locator('.unsaved-label').first().isVisible()));
    await number.fill('UI-TEST');
    await page.locator('[name=datev_invoice_date]').fill('2026-07-12');
    const first = page.locator('[data-invoice-line]').first();
    if (!(await first.locator('[name=line_comments]').isVisible())) await first.locator('.invoice-comment summary').click();
    await first.locator('[name=line_comments]').fill('Testbegründung');
    await first.locator('[data-line-discount-unit]').selectOption('percent');
    await first.locator('[data-line-discount-kind]').selectOption('surcharge');
    await first.locator('[data-line-discount-value]').fill('5');
    const second = page.locator('[data-invoice-line]').nth(1);
    await second.locator('[data-line-discount-kind]').selectOption('discount');
    await second.locator('[data-line-discount-unit]').selectOption('absolute');
    await second.locator('[data-line-discount-value]').fill('30');
    assert.match(await page.locator('[data-invoice-discount]').textContent(), /\+20,00/);
    assert(await page.locator('.unsaved-label').first().isVisible());
    assert.match(await page.locator('[data-preview=net]').textContent(), /12\.020,00/);
    const [post] = await Promise.all([page.waitForResponse(r => r.url().endsWith('/finalize')),
      page.getByRole('button', {name:'Speichern und finalisieren'}).click()]);
    assert.equal(post.status(),303);
    await page.waitForSelector('.status.finalized');
    assert.equal(await first.locator('[name=line_comments]').inputValue(),'Testbegründung');
    assert.match(await page.locator('[data-preview=net]').textContent(), /12\.020,00/);
    await page.goto(base + '/analytics?year=2026');
    const {discounts, surcharges, balance} = JSON.parse(await page.locator('#analytics-chart-data').textContent()).adjustments;
    assert.deepEqual([discounts[6], surcharges[6], balance[6]], [-3000, 5000, 2000]);
    assert.deepEqual(errors, []);
    console.log("Profile, timelines, columns, selection and finalization OK");
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
