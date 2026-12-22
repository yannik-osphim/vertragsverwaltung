const workflow = document.querySelector('.my-day');
if (workflow) {
  const links = workflow.querySelectorAll('.day-step');
  for (const link of links) {
    link.addEventListener('click', event => {
      if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey || event.button) return;
      event.preventDefault();
      for (const other of links) other.removeAttribute('aria-current');
      link.setAttribute('aria-current', 'step');
      const panel = document.getElementById(link.getAttribute('aria-controls'));
      workflow.querySelector('[name="step"]').value = new URL(link.href).searchParams.get('step');
      history.replaceState(null, '', link.href);
      panel.focus({ preventScroll: true });
      panel.scrollIntoView({ block: 'start' });
    });
  }
  const scope = workflow.querySelector('#day-contract');
  scope.addEventListener('change', () => scope.form.requestSubmit());

  const approvals = workflow.querySelector('#day-approvals');
  if (approvals) {
    const reviews = workflow.querySelector('#day-freigaben');
    const boxes = [...reviews.querySelectorAll('[name="entry_ids"]')];
    const groups = [...reviews.querySelectorAll('.day-group')].map(group => ({
      check: group.querySelector('[data-group-check]'),
      entries: [...group.querySelectorAll('[name="entry_ids"]')],
    }));
    const clear = approvals.querySelector('[data-clear-entries]');
    const days = approvals.dataset.unit === 'day';
    const format = new Intl.NumberFormat('de-DE', {minimumFractionDigits: 2, maximumFractionDigits: 2});

    function refreshApprovals() {
      for (const {check, entries} of groups) {
        const count = entries.filter(entry => entry.checked).length;
        check.checked = count === entries.length;
        check.indeterminate = count > 0 && !check.checked;
      }
      const selected = boxes.filter(box => box.checked);
      const hours = selected.reduce((sum, box) => sum + Number(box.dataset.hours), 0);
      const quantity = days ? format.format(hours / Number(approvals.dataset.workday)) + ' AT' : format.format(hours) + ' h';
      approvals.hidden = !selected.length;
      approvals.querySelector('[type="submit"]').disabled = !selected.length;
      approvals.querySelector('output').textContent = selected.length + ' ausgewählt · ' + quantity;
    }

    for (const {check, entries} of groups) {
      check.hidden = false;
      check.addEventListener('change', () => {
        for (const entry of entries) entry.checked = check.checked;
      });
    }
    clear.hidden = false;
    clear.addEventListener('click', () => {
      for (const box of boxes) box.checked = false;
      refreshApprovals();
    });
    reviews.addEventListener('change', refreshApprovals);
    window.addEventListener('pageshow', refreshApprovals);
    refreshApprovals();
  }

  // The dropdown and the confirmation dialog share the actual form controls.
  for (const group of workflow.querySelectorAll('.day-billing')) {
    const picker = group.querySelector('.day-picker');
    if (!picker.showPopover) continue;
    const trigger = document.getElementById(group.dataset.row).querySelector('.day-picker-toggle');
    const lines = group.querySelector('.day-lines');
    const actions = group.querySelector('.billing-actions');
    trigger.hidden = picker.hidden = false;
    function placePicker() {
      const rect = trigger.getBoundingClientRect();
      const gap = 8;
      const above = rect.top - gap;
      const below = window.innerHeight - rect.bottom - gap;
      const up = below < 320 && above > below;
      picker.style.maxHeight = Math.max(100, (up ? above : below) - gap) + 'px';
      picker.style.left = Math.max(gap, Math.min(rect.left, window.innerWidth - picker.offsetWidth - gap)) + 'px';
      picker.style.top = (up ? rect.top - gap - picker.offsetHeight : rect.bottom + gap) + 'px';
    }
    picker.addEventListener('beforetoggle', event => {
      if (event.newState === 'open') {
        picker.querySelector('.day-picker-head').after(lines);
        requestAnimationFrame(placePicker);
        window.addEventListener('resize', placePicker);
        window.addEventListener('scroll', placePicker);
      } else {
        actions.before(lines);
        window.removeEventListener('resize', placePicker);
        window.removeEventListener('scroll', placePicker);
      }
    });
  }

  workflow.addEventListener('click', event => {
    const trigger = event.target.closest('[data-dialog]');
    if (trigger && !event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey) {
      if (trigger.getAttribute('aria-disabled') === 'true') {
        event.preventDefault();
        return;
      }
      const dialog = document.getElementById(trigger.dataset.dialog);
      if (dialog?.showModal) {
        event.preventDefault();
        dialog.showModal();
      }
    }
    if (event.target.closest('[data-close]')) event.target.closest('dialog').close();
  });
}
