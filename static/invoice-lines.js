(function () {
  const form = document.querySelector('[data-invoice-discount-form]');
  if (!form) return;
  const formatter = new Intl.NumberFormat('de-DE', { style: 'currency', currency: form.dataset.currency || 'EUR' });
  const money = cents => formatter.format(cents / 100);

  const changeMoney = cents => (cents > 0 ? '+' : '') + money(cents);

  // Round the positive magnitude before applying the direction of the adjustment.
  function hundredths(raw) {
    let value = raw.trim();
    if (!value) return 0;
    if (!/^(?:\d+(?:[.,]\d+)?|[.,]\d+|\d{1,3}(?:\.\d{3})+,\d+)$/.test(value)) return NaN;
    if (value.includes(',')) value = value.replace(/\./g, '').replace(',', '.');
    const [whole, fraction = ''] = value.split('.');
    const result = Number(whole) * 100 + Number(fraction.padEnd(2, '0').slice(0, 2)) + (fraction[2] >= '5' ? 1 : 0);
    return Number.isSafeInteger(result) ? result : NaN;
  }

  function recalculate() {
    let subtotal = 0;
    let balance = 0;
    let valid = true;
    for (const row of form.querySelectorAll('[data-invoice-line]')) {
      const base = row.querySelector('[name="line_subtotal_amounts"]');
      const amount = base ? hundredths(base.value) : Number(row.dataset.subtotalCents);
      const input = row.querySelector('[data-line-discount-value]');
      const percent = row.querySelector('[data-line-discount-unit]').value === 'percent';
      const value = hundredths(input.value);
      const surcharge = row.querySelector('[data-line-discount-kind]').value === 'surcharge';
      const error = !Number.isFinite(value) ? 'Wert ohne Vorzeichen eingeben.' :
        !surcharge && percent && value > 10000 ? 'Höchstens 100 % Rabatt.' : '';
      input.setCustomValidity(error);
      if (base) base.setCustomValidity(amount > 0 ? '' : 'Bitte einen positiven Betrag eingeben.');
      const lineValid = !error && Number.isFinite(amount) && (base ? amount > 0 : amount >= 0);
      const magnitude = percent ? Math.round(amount * value / 10000) : value;
      const change = surcharge ? magnitude : -Math.min(amount, magnitude);
      const hint = row.querySelector('[data-line-discount-amount]');
      hint.classList.toggle('invalid', Boolean(error));
      hint.textContent = error || (lineValid && change ? changeMoney(change) : '');
      row.querySelector('[data-line-net]').textContent = lineValid ? money(amount + change) : '-';
      subtotal += amount;
      balance += change;
      valid = valid && lineValid;
    }
    const target = form.querySelector('[data-invoice-discount]');
    if (target) target.textContent = valid ? changeMoney(balance) : '-';
    const net = subtotal + balance;
    form.querySelector('[data-invoice-net]').textContent = valid ? money(net) : '-';
    const vat = Math.round(net * Number(form.dataset.vat || 0) / 100);
    const totals = {net: money(net), vat: money(vat), gross: money(net + vat), adjustment: changeMoney(balance)};
    document.querySelectorAll('[data-preview]').forEach(node => {
      const field = node.dataset.preview;
      node.textContent = valid ? totals[field] : '-';
    });
  }

  const labels = [...document.querySelectorAll('.unsaved-label')];
  const invalidPost = labels.some(label => !label.hidden);
  let dirty = invalidPost;
  let linesChanged = invalidPost;
  const datev = [...document.querySelectorAll('.datev-finalize-form input')];
  const pendingDatev = () => datev.some(field => field.value !== field.defaultValue);
  document.addEventListener('DOMContentLoaded', () => {
    // Capture after the rich text editor has normalized existing descriptions.
    const fields = [...form.querySelectorAll('[data-invoice-line] [name]')];
    const initial = fields.map(field => field.value);
    function refresh(event) {
      if (!event.target.closest('.datev-finalize-form, [data-invoice-line]')) return;
      linesChanged = invalidPost || fields.some((field, i) => field.value !== initial[i]);
      dirty = linesChanged || pendingDatev();
      labels.forEach(label => { label.hidden = !dirty; });
      recalculate();
    }
    document.addEventListener('input', refresh);
    document.addEventListener('change', refresh);
  });
  // Enter in an input must never implicitly activate the finalization button.
  document.addEventListener('keydown', event => {
    if (event.key === 'Enter' && event.target.tagName === 'INPUT' && event.target.form === form) event.preventDefault();
  });
  window.addEventListener('beforeunload', event => {
    if (dirty) { event.preventDefault(); event.returnValue = true; }
  });
  form.addEventListener('submit', event => {
    const invalid = form.querySelector('[data-line-discount-value]:invalid');
    if (invalid) {
      event.preventDefault();
      invalid.reportValidity();
      return;
    }
    if (event.submitter?.formNoValidate && pendingDatev() &&
        !confirm('Nur die Positionen speichern und die Eingaben zu DATEV verwerfen?')) {
      event.preventDefault();
      return;
    }
    dirty = false;
  });
  document.querySelector('form.datev-finalize-form')?.addEventListener('submit', () => {
    if (!linesChanged) dirty = false;
  });
  recalculate();
})();
