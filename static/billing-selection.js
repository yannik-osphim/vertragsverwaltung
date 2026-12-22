document.querySelectorAll(".billing-group-body").forEach(group => {
  const total = group.querySelector(".selection-total");
  if (!total) return;
  const lines = [...group.querySelectorAll("[name=selected_line_keys]")];
  const toggle = group.querySelector("[data-toggle-lines]");
  const submit = group.querySelector("button[type=submit]");
  const row = group.dataset.row && document.getElementById(group.dataset.row);
  const all = group.querySelector("[data-all-lines]");
  const format = new Intl.NumberFormat("de-DE", {
    style: "currency", currency: total.dataset.currency || "EUR", currencyDisplay: row ? "code" : "symbol"
  });
  const byKey = new Map(lines.map(line => [line.value, line]));
  const suspended = new Set();
  function update() {
    // Travel charges can only be included together with their service.
    for (const line of lines) {
      if (!line.dataset.parentKey) continue;
      line.disabled = !byKey.get(line.dataset.parentKey)?.checked;
      if (line.disabled && line.checked) {
        suspended.add(line);
        line.checked = false;
      } else if (!line.disabled && suspended.delete(line)) {
        line.checked = true;
      }
    }
    const checked = lines.filter(input => input.checked);
    const cents = checked.reduce((sum, line) => sum + Number(line.dataset.cents), 0);
    const count = checked.length + " von " + lines.length;
    const amount = format.format(cents / 100);
    toggle.textContent = checked.length ? "Auswahl aufheben" : "Alle auswählen";
    submit.disabled = checked.length === 0;
    total.textContent = count + " ausgewählt · " + amount + " netto";
    if (!row) return;

    all.checked = checked.length === lines.length;
    all.indeterminate = checked.length > 0 && !all.checked;
    group.querySelector("[data-picker-total]").textContent = amount;
    row.querySelector("[data-picked-count]").textContent = count;
    row.querySelector("[data-selected-total]").textContent = amount;
    for (const value of row.querySelectorAll("[data-kind-total]")) {
      const subtotal = checked.filter(line => line.dataset.kind === value.dataset.kindTotal)
        .reduce((sum, line) => sum + Number(line.dataset.cents), 0);
      value.textContent = format.format(subtotal / 100);
    }
    row.querySelector("[data-dialog]").setAttribute("aria-disabled", String(!checked.length));
    row.dispatchEvent(new Event("change", { bubbles: true }));
  }
  toggle.hidden = false;
  function setAll(selected) {
    suspended.clear();
    lines.forEach(input => { input.checked = selected; });
  }
  toggle.addEventListener("click", () => {
    setAll(!lines.some(input => input.checked));
    update();
  });
  all?.addEventListener("change", () => setAll(all.checked));
  group.addEventListener("change", update);
  window.addEventListener("pageshow", update);
  update();
});
