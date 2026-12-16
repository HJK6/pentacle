'use strict';

const { drawBlocks, icon, make } = require('./question_blocks');
const model = require('./question_card_model');
const { mountReview } = require('./question_review');
const { mountReport } = require('./question_report');
const { mountSecret } = require('./question_secret');

// The typed form: one question drawn as its card. It is built once per mount and painted in place
// when its draft changes, so a note typed in one place appears in every other place that draws it.
function mountTypedForm(api, parent, mount, item, card, opts = {}) {
  const { doc } = api;
  const current = api.stateFor(item.id);
  const draft = current.draft;
  // Option labels as drawn; values, and so every answer, as delivered.
  const notification = item.shown;
  const options = model.rawOptions(notification);
  const questionModel = item.model || {};
  const multi = questionModel.response_mode === 'multi_choice';
  const kind = card.kind;
  const routine = card.subkind === 'routine';
  const reportCard = kind === 'review' && card.subkind === 'report';
  const secretCard = model.isSecretCard(card);
  const codeCard = kind === 'action' && !!card.input;
  const plainAction = kind === 'action' && !card.input;
  const noOwn = routine || kind === 'review' || codeCard || secretCard;
  const entry = model.entryOption(notification);

  if (!draft.seeded) {
    draft.seeded = true;
    if (card.recommended !== undefined) { draft.values = [String(card.recommended)]; draft.mode = 'pick'; draft.clicked = false; }
  }

  const form = make(doc, 'div', 'next-question-form nq-form', null);
  form.dataset.questionId = item.id;
  form.dataset.kind = kind;
  if (card.subkind) form.dataset.subkind = card.subkind;
  const painters = [];

  // ---- head: kind, source, title, deadline
  const kindRow = make(doc, 'div', 'nq-kind', form);
  kindRow.dataset.testid = 'next-question-kind';
  kindRow.appendChild(icon(doc, reportCard ? 'report' : secretCard ? 'lock' : kind, 14));
  make(doc, 'span', '', kindRow, model.kindLine(card));
  opts.renderSource?.(form);
  make(doc, 'p', 'nq-title', form, item.title);
  if (card.deadline) {
    const due = make(doc, 'div', 'nq-due', form);
    due.appendChild(icon(doc, 'clock', 14));
    make(doc, 'span', '', due, card.deadline);
  }

  const drawEnv = { pictures: api.pictures };
  const review = kind === 'review' && !reportCard ? mountReview(api, form, item, card, current) : null;
  if (card.blocks?.length) drawBlocks(doc, card.blocks, form, drawEnv);
  else if ((questionModel.prompt || '').trim()) make(doc, 'p', 'next-question-prompt nq-body', form, questionModel.prompt.trim());
  const report = reportCard ? mountReport(api, form, item, card, current) : null;
  const secret = secretCard ? mountSecret(api, form, item, card) : null;

  const select = (value, byClick = true) => {
    const text = String(value);
    if (multi) {
      const set = new Set(draft.values.map(String));
      if (set.has(text)) set.delete(text); else set.add(text);
      draft.values = [...set];
      draft.mode = draft.values.length ? 'pick' : null;
    } else if (draft.values.length === 1 && String(draft.values[0]) === text && byClick) {
      draft.values = [];
      draft.mode = null;
    } else {
      draft.values = [text];
      draft.mode = 'pick';
    }
    draft.clicked = true;
    api.syncForms(item.id);
  };

  // ---- answer area
  if (kind === 'input' && !secretCard) buildInputField(true);
  else if (codeCard) { buildInputField(false); buildOptionChips(options); }
  else if (plainAction) api.later.mountRow(form, item);
  else if (!routine && kind !== 'review' && !secretCard && options.length) buildOptions();

  if (card.blocks_after?.length) drawBlocks(doc, card.blocks_after, form, drawEnv);

  // ---- the text field
  let own = null;
  if (!noOwn) {
    own = make(doc, 'textarea', 'next-question-own', form);
    own.rows = 2;
    own.addEventListener('input', () => {
      draft.text = own.value;
      // Typing over a recommendation he has not clicked replaces it; a selection he clicked stays.
      if (!draft.clicked && draft.values.length) { draft.values = []; draft.mode = null; }
      api.syncForms(item.id);
    });
    own.addEventListener('keydown', event => {
      if (event.key !== 'Enter' || event.shiftKey || event.isComposing) return;
      event.preventDefault();
      if (kind === 'action' && !draft.text.trim()) return;
      sendPrimary();
    });
    painters.push(() => {
      if (own.value !== draft.text) own.value = draft.text;
      own.classList.toggle('is-active', !!draft.text.trim());
      const placeholder = kind === 'input' ? 'Add a note'
        : draft.values.length ? 'Add a note'
          : kind === 'check' ? 'Or say what you saw' : 'Or write your own answer';
      own.placeholder = placeholder;
      own.setAttribute('aria-label', draft.values.length || kind === 'input' ? 'Add a note' : placeholder === 'Or say what you saw' ? 'What you saw' : 'Your own answer');
    });
  }

  review?.mountFeedback(form);
  report?.mountReject(form);

  // ---- chips above the footer (an action card without a code field)
  const chipsHost = plainAction ? make(doc, 'div', 'nq-chips nq-answer-chips', form) : null;

  // ---- footer
  const actions = make(doc, 'div', `next-question-actions nq-footer${routine || kind === 'review' ? ' nq-two' : ''}`, form);
  const footerHost = make(doc, 'div', 'nq-footer-main', actions);
  const laterHost = make(doc, 'div', 'nq-footer-later', actions);
  if (!plainAction) api.later.mount(form, laterHost, item, !!opts.isLater);
  else if (opts.isLater) api.later.mountBringBack(laterHost, item);
  let footerSignature = null;
  let primaryButton = null;

  function sendPrimary() {
    if (kind === 'review' || routine || secretCard) return;
    const prepared = plainAction ? model.actionAnswer(notification, card, draft) : model.primaryAnswer(notification, card, draft, multi);
    if (prepared) void api.send(item, false, prepared);
  }

  function primaryLabel() {
    if (kind === 'input') {
      const words = model.valueWords(card, draft);
      return words ? `Send ${words}` : 'Send';
    }
    if (codeCard) return 'Send code';
    return 'Send answer';
  }

  function buildFooter() {
    footerHost.replaceChildren();
    primaryButton = null;
    const button = (label, className, activate) => {
      const control = make(doc, 'button', className, footerHost, label);
      control.type = 'button';
      control.addEventListener('click', activate);
      return control;
    };
    if (routine) {
      const [first, second] = options;
      button(second.label, 'nq-secondary nq-routine-second', () => void api.send(item, false, model.optionAnswer(notification, second.value)));
      primaryButton = button(first.label, 'next-question-send nq-primary nq-routine-first', () => void api.send(item, false, model.optionAnswer(notification, first.value)));
      return;
    }
    if (report) { primaryButton = report.footer(button); return; }
    if (secret) { primaryButton = secret.footer(button); return; }
    if (kind === 'review') {
      button('Give feedback', 'nq-secondary', () => review.openFeedback());
      const approve = button('', 'next-question-send nq-primary nq-approve', () => void api.send(item, false, model.optionAnswer(notification, options[0].value)));
      approve.append(icon(doc, 'ok', 14, 2.6), make(doc, 'span', 'nq-approve-label', null, options[0].label));
      approve.title = options[0].label;
      primaryButton = approve;
      return;
    }
    button('Skip', 'next-question-skip', () => void api.send(item, true));
    primaryButton = button(primaryLabel(), 'next-question-send nq-primary', sendPrimary);
  }

  function paintFooter() {
    const hasText = !!draft.text.trim();
    const feedbackOpen = (kind === 'review' && !!draft.feedback) || !!report?.rejectOpen();
    const signature = `${kind}|${plainAction ? hasText : ''}|${feedbackOpen}|${report ? report.footerKey() : ''}|${secret ? secret.footerKey() : ''}`;
    if (signature !== footerSignature) { footerSignature = signature; buildFooter(); }
    footerHost.hidden = feedbackOpen;
    laterHost.hidden = feedbackOpen;
    if (secret) primaryButton.dataset.paintDisabled = String(secret.saveDisabled());
    else if (primaryButton && !routine && kind !== 'review') {
      primaryButton.textContent = plainAction ? (hasText ? 'Send answer' : options[0].label) : primaryLabel();
      primaryButton.dataset.paintDisabled = String(!plainAction && !model.primaryAnswer(notification, card, draft, multi));
    }
    if (report) for (const control of footerHost.querySelectorAll('button')) control.dataset.paintDisabled = String(report.undecided());
    if (chipsHost) {
      chipsHost.replaceChildren();
      const chips = hasText ? options : options.slice(1);
      for (const option of chips) {
        const chip = make(doc, 'button', 'nq-chip', chipsHost, option.label);
        chip.type = 'button';
        chip.dataset.optionValue = String(option.value);
        chip.addEventListener('click', () => void api.send(item, false, model.optionAnswer(notification, option.value, hasText ? draft.text.trim() : '')));
      }
      chipsHost.hidden = !chips.length;
    }
  }
  painters.push(paintFooter);

  // ---- pieces
  function buildOptions() {
    if (model.hasPictures(options)) { buildPictureOptions(); return; }
    const list = make(doc, 'div', 'next-question-options nq-options', form);
    list.setAttribute('role', multi ? 'group' : 'radiogroup');
    list.setAttribute('aria-label', 'Answers');
    const recommended = String(card.recommended ?? '');
    const mark = (target, option) => {
      if (recommended && String(option.value) === recommended) make(doc, 'em', 'nq-rec', target, 'RECOMMENDED');
    };
    for (const row of model.optionRows(options)) {
      if (row.group !== undefined) buildGroupRow(list, row, mark);
      else if (row.option.entry) buildEntryRow(list, row.option, mark);
      else buildPlainRow(list, row.option, mark);
    }
  }

  function setSelected(node, on) {
    node.classList.toggle('is-selected', on);
    node.setAttribute('aria-checked', String(on));
  }

  function buildPlainRow(list, option, mark) {
    const button = make(doc, 'button', 'next-question-option', list);
    button.type = 'button';
    button.dataset.optionValue = String(option.value);
    button.setAttribute('role', multi ? 'checkbox' : 'radio');
    button.setAttribute('aria-checked', 'false');
    make(doc, 'span', 'next-question-mark', button).setAttribute('aria-hidden', 'true');
    const words = make(doc, 'span', 'nq-option-words', button);
    const titleRow = make(doc, 'span', 'nq-option-title', words);
    make(doc, 'span', 'next-question-option-label', titleRow, option.label);
    mark(titleRow, option);
    if (option.description) make(doc, 'span', 'next-question-option-description', words, option.description);
    button.addEventListener('click', () => select(option.value));
    painters.push(() => setSelected(button, draft.values.map(String).includes(String(option.value))));
  }

  function buildGroupRow(list, row, mark) {
    const box = make(doc, 'div', 'next-question-option nq-group', list);
    box.tabIndex = 0;
    box.setAttribute('role', 'radio');
    box.setAttribute('aria-checked', 'false');
    make(doc, 'span', 'next-question-mark', box).setAttribute('aria-hidden', 'true');
    const words = make(doc, 'span', 'nq-option-words', box);
    const titleRow = make(doc, 'span', 'nq-option-title', words);
    make(doc, 'span', 'next-question-option-label', titleRow, row.group);
    for (const option of row.options) mark(titleRow, option);
    const chips = make(doc, 'div', 'nq-chips', words);
    make(doc, 'span', 'nq-label', chips, 'Applies to');
    const chipFor = new Map();
    for (const option of row.options) {
      const chip = make(doc, 'button', 'nq-chip', chips, option.chip);
      chip.type = 'button';
      chip.dataset.optionValue = String(option.value);
      chip.addEventListener('click', event => { event.stopPropagation(); select(option.value, false); });
      chipFor.set(String(option.value), chip);
    }
    const values = row.options.map(option => String(option.value));
    const choose = () => {
      const chosen = values.find(value => draft.values.map(String).includes(value));
      if (chosen) { select(chosen); return; }
      const rec = row.options.find(option => String(option.value) === String(card.recommended));
      select((rec || row.options[0]).value, false);
    };
    box.addEventListener('click', choose);
    box.addEventListener('keydown', event => { if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); choose(); } });
    painters.push(() => {
      const picked = values.filter(value => draft.values.map(String).includes(value));
      setSelected(box, picked.length > 0);
      for (const [value, chip] of chipFor) chip.classList.toggle('is-on', picked.includes(value));
    });
  }

  function buildEntryRow(list, option, mark) {
    const box = make(doc, 'div', 'next-question-option nq-entry', list);
    box.tabIndex = 0;
    box.setAttribute('role', 'radio');
    box.setAttribute('aria-checked', 'false');
    make(doc, 'span', 'next-question-mark', box).setAttribute('aria-hidden', 'true');
    const words = make(doc, 'span', 'nq-option-words', box);
    const titleRow = make(doc, 'span', 'nq-option-title', words);
    make(doc, 'span', 'next-question-option-label', titleRow, option.label);
    mark(titleRow, option);
    if (option.description) make(doc, 'span', 'next-question-option-description', words, option.description);
    const stepper = make(doc, 'span', 'nq-stepper', box);
    const step = by => {
      const spec = option.entry;
      const next = Math.max(spec.min, Math.min(spec.max, model.entryNumber(option, draft) + by * spec.step));
      draft.entry = next;
      draft.values = [String(option.value)];
      draft.mode = 'pick';
      draft.clicked = true;
      api.syncForms(item.id);
    };
    const minus = make(doc, 'button', 'nq-step', stepper, '−'); minus.type = 'button'; minus.setAttribute('aria-label', 'Lower');
    const shown = make(doc, 'b', 'nq-step-value', stepper);
    const plus = make(doc, 'button', 'nq-step', stepper, '+'); plus.type = 'button'; plus.setAttribute('aria-label', 'Raise');
    minus.addEventListener('click', event => { event.stopPropagation(); step(-1); });
    plus.addEventListener('click', event => { event.stopPropagation(); step(1); });
    box.addEventListener('click', () => select(option.value));
    box.addEventListener('keydown', event => { if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); select(option.value); } });
    painters.push(() => {
      shown.textContent = model.entryWords(option, draft);
      setSelected(box, draft.values.map(String).includes(String(option.value)));
      minus.dataset.paintDisabled = String(model.entryNumber(option, draft) <= option.entry.min);
      plus.dataset.paintDisabled = String(model.entryNumber(option, draft) >= option.entry.max);
    });
  }

  function buildPictureOptions() {
    const tiles = make(doc, 'div', 'nq-pictures', form);
    tiles.setAttribute('role', 'radiogroup');
    tiles.setAttribute('aria-label', 'Answers');
    const tileFor = new Map();
    for (const option of options) {
      const tile = make(doc, 'button', 'next-question-option nq-tile', tiles);
      tile.type = 'button';
      tile.dataset.optionValue = String(option.value);
      tile.setAttribute('role', 'radio');
      tile.setAttribute('aria-checked', 'false');
      tile.appendChild(api.pictures.frame(option.image.blob, option.image.alt, 'nq-tile-pic'));
      make(doc, 'span', 'next-question-option-label', tile, option.label);
      if (option.description) make(doc, 'span', 'next-question-option-description', tile, option.description);
      tile.addEventListener('click', () => select(option.value));
      tileFor.set(String(option.value), tile);
    }
    const big = make(doc, 'div', 'nq-big', form);
    painters.push(() => {
      let shownOption = null;
      for (const option of options) {
        const on = draft.values.map(String).includes(String(option.value));
        setSelected(tileFor.get(String(option.value)), on);
        if (on) shownOption = option;
      }
      big.replaceChildren();
      big.hidden = !shownOption;
      if (shownOption) {
        make(doc, 'span', 'nq-label', big, `${shownOption.label}, shown larger`);
        big.appendChild(api.pictures.frame(shownOption.image.blob, shownOption.image.alt, 'nq-big-pic'));
      }
    });
  }

  function buildOptionChips(list) {
    const row = make(doc, 'div', 'nq-chips', form);
    for (const option of list) {
      const chip = make(doc, 'button', 'nq-chip', row, option.label);
      chip.type = 'button';
      chip.dataset.optionValue = String(option.value);
      chip.addEventListener('click', () => void api.send(item, false, model.optionAnswer(notification, option.value)));
    }
  }

  function buildInputField(withUnits) {
    const field = make(doc, 'div', `nq-field${card.input.type === 'code' ? ' code' : ''}`, form);
    const input = make(doc, 'input', 'nq-input', field);
    input.type = 'text';
    input.inputMode = card.input.type === 'number' ? 'decimal' : 'text';
    input.placeholder = card.input.placeholder || (card.input.type === 'number' ? '0' : '');
    input.setAttribute('aria-label', item.title);
    input.autocomplete = 'off';
    input.addEventListener('input', () => { draft.value = input.value; api.syncForms(item.id); });
    input.addEventListener('keydown', event => {
      if (event.key !== 'Enter' || event.isComposing) return;
      event.preventDefault();
      sendPrimary();
    });
    let unitButtons = null;
    if (withUnits && model.units(card).length) {
      const segment = make(doc, 'span', 'nq-seg', field);
      unitButtons = new Map();
      for (const unit of model.units(card)) {
        const button = make(doc, 'button', '', segment, unit);
        button.type = 'button';
        button.addEventListener('click', () => { draft.unit = unit; api.syncForms(item.id); });
        unitButtons.set(unit, button);
      }
    } else if (codeCard && typeof doc.defaultView?.navigator?.clipboard?.readText === 'function') {
      const paste = make(doc, 'button', 'nq-paste', field, 'Paste');
      paste.type = 'button';
      paste.addEventListener('click', async () => {
        try {
          const clip = await doc.defaultView.navigator.clipboard.readText();
          if (typeof clip === 'string' && clip) { draft.value = clip.trim(); api.syncForms(item.id); }
        } catch (_) { /* a refused read changes nothing */ }
      });
    }
    painters.push(() => {
      if (input.value !== draft.value) input.value = draft.value;
      if (unitButtons) for (const [unit, button] of unitButtons) button.classList.toggle('on', unit === model.currentUnit(card, draft));
    });
  }

  function paint() {
    for (const painter of painters) painter();
    review?.paint();
    report?.paint();
    secret?.paint();
    const blocked = api.isBlocked(item) || !!secret?.busy();
    form.querySelectorAll('button,textarea,input').forEach(control => {
      control.disabled = blocked || control.dataset.laterDisabled === 'true' || control.dataset.paintDisabled === 'true';
    });
  }

  form.__typed = { paint };
  parent.appendChild(form);
  api.registerForm(mount, form, item);
  paint();
  return form;
}

module.exports = { mountTypedForm };
