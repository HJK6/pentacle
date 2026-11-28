'use strict';

const updatedDate = new Intl.DateTimeFormat('en-GB', { day: 'numeric', month: 'short', timeZone: 'UTC' });

function partSize(part) {
  return [...(part.dimensions ?? [])].sort((a, b) => b - a).join(' × ');
}

function renderDetails(dom, parent, sheet, view, options = {}) {
  const { add, button } = dom;
  const { selected, hidden = new Set(), onSelect, onHide, onShowAll } = options;
  parent.replaceChildren();
  const head = add(parent, 'div', 'forge-details-head');
  add(head, 'h1', '', sheet.title);
  if (sheet.updated) add(head, 'p', 'forge-date', 'Updated ' + updatedDate.format(new Date(sheet.updated)));
  if (sheet.summary) add(head, 'p', 'forge-summary', sheet.summary);

  if (sheet.facts?.length) {
    const facts = add(parent, 'dl', 'forge-facts');
    for (const { label, value, url: source } of sheet.facts) {
      add(facts, 'dt', '', label);
      const cell = add(facts, 'dd', '', source ? undefined : value);
      if (source) {
        const link = add(cell, 'a', '', value);
        link.href = source;
        link.target = '_blank';
        link.rel = 'noopener noreferrer';
      }
    }
  }
  if (sheet.changes?.length) {
    add(parent, 'h2', '', 'Changes');
    const changes = add(parent, 'dl', 'forge-facts');
    for (const { label, from, to } of sheet.changes) {
      add(changes, 'dt', '', label);
      const value = add(changes, 'dd');
      if (from) add(value, 's', '', from);
      add(value, 'span', '', to);
    }
  }
  if (sheet.unverified?.length) {
    add(parent, 'h2', '', 'Unverified');
    const warnings = add(parent, 'ul', 'forge-unverified');
    for (const warning of sheet.unverified) add(warnings, 'li', '', warning);
  }

  if (!view.parts?.length) return;
  const heading = add(parent, 'h2', '', 'Parts');
  if (hidden.size) button(heading, 'Show all', 'forge-show-all', onShowAll);
  else add(heading, 'small', '', 'mm');
  for (const [role, label] of [['print', ''], ['hardware', 'Bought'], ['reference', 'For reference']]) {
    const parts = view.parts.filter(part => part.role === role);
    if (!parts.length) continue;
    if (label) add(parent, 'h3', '', label);
    const list = add(parent, 'ul', 'forge-parts');
    for (const part of parts) {
      const isHidden = hidden.has(part.id);
      const row = add(list, 'li', 'forge-part');
      row.dataset.part = part.id;
      const choice = button(row, '', 'forge-part-choice', () => onSelect?.(part.id));
      choice.disabled = isHidden;
      choice.setAttribute('aria-pressed', String(part.id === selected));
      const swatch = add(choice, 'i', 'forge-swatch');
      swatch.style.backgroundColor = part.color;
      add(choice, 'span', '', part.name);
      if (part.copy_count > 1) add(choice, 'small', 'forge-copies', '×' + part.copy_count);
      if (part.dimensions?.length) add(choice, 'small', 'forge-part-size', partSize(part));
      const hide = button(row, (isHidden ? 'Show ' : 'Hide ') + part.name, 'forge-part-eye',
        () => onHide?.(part.id), isHidden ? 'eyeOff' : 'eye');
      hide.setAttribute('aria-pressed', String(isHidden));
    }
  }
}

module.exports = { renderDetails, partSize };
