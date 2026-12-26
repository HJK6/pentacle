'use strict';

const { icon, make } = require('./question_blocks');
const model = require('./question_card_model');

// A secret to enter on its card (input, subkind secret): one field per entry, hidden as typed with an
// eye that shows it, where it is kept and what uses it, the decline, then Skip and Save. The values live
// only in this card's fields and the controller's entry for it (api.secretEntry), never in the draft,
// storage, the console or an answer; Save sends them to the store with secret.put.
// Lines a shown value takes where the browser cannot size the box to its content.
const rows = value => Math.max(1, Math.ceil(value.length / 28));

function mountSecret(api, form, item, card) {
  const { doc } = api;
  const entry = api.secretEntry(item.id);
  const secret = card.secret;
  const many = secret.fields.length > 1;
  const painters = [];

  for (const field of secret.fields) {
    if (many) make(doc, 'span', 'nq-label nq-secret-label', form, field.label);
    const box = make(doc, 'div', `nq-field nq-secret-field${field.secret ? ' is-secret' : ''}`, form);
    box.dataset.fieldId = field.id;
    if (field.secret) make(doc, 'span', 'nq-secret-lock', box).appendChild(icon(doc, 'lock', 15));
    let control = null;
    let eye = null;
    // Shown, a secret wraps so every character can be checked; hidden, it is one line of dots. The
    // toggle swaps the control and puts the value and the cursor back where they were.
    const build = () => {
      const shown = field.secret && !!entry.shown[field.id];
      const at = control && doc.activeElement === control ? [control.selectionStart, control.selectionEnd] : null;
      const next = make(doc, shown ? 'textarea' : 'input', 'nq-input nq-secret-input', null);
      if (!shown) next.type = field.secret ? 'password' : 'text';
      next.placeholder = field.placeholder || '';
      next.setAttribute('aria-label', field.label);
      next.setAttribute('autocomplete', 'off');
      next.spellcheck = false;
      next.setAttribute('spellcheck', 'false');
      next.setAttribute('autocapitalize', 'off');
      next.setAttribute('autocorrect', 'off');
      next.dataset.secretField = field.id;
      next.value = entry.values[field.id] || '';
      const fit = () => { if (shown) next.rows = rows(next.value); };
      fit();
      next.addEventListener('input', () => {
        entry.values[field.id] = next.value;
        fit();
        entry.error = '';
        api.syncForms(item.id);
      });
      next.addEventListener('keydown', event => {
        if (event.key !== 'Enter' || event.shiftKey || event.isComposing) return;
        event.preventDefault();
        save();
      });
      if (control) control.replaceWith(next); else box.appendChild(next);
      control = next;
      box.classList.toggle('is-tall', shown);
      if (eye) box.appendChild(eye);
      if (at) { control.focus(); control.setSelectionRange?.(at[0], at[1]); }
      return shown;
    };
    let shownNow = build();
    if (field.secret) {
      eye = make(doc, 'button', 'nq-secret-eye', box);
      eye.type = 'button';
      // Pressing the eye leaves the focus, and so the cursor, in the field.
      eye.addEventListener('mousedown', event => event.preventDefault());
      eye.addEventListener('click', () => {
        const caret = doc.activeElement === control ? [control.selectionStart, control.selectionEnd] : [control.value.length, control.value.length];
        entry.shown[field.id] = !entry.shown[field.id];
        shownNow = build();
        control.focus();
        control.setSelectionRange?.(caret[0], caret[1]);
        paintEye();
        api.syncForms(item.id);
      });
    }
    function paintEye() {
      if (!eye) return;
      const shown = !!entry.shown[field.id];
      eye.replaceChildren(icon(doc, shown ? 'eyeoff' : 'eye', 16));
      eye.setAttribute('aria-label', shown ? 'Hide' : 'Show');
      eye.title = shown ? 'Hide' : 'Show';
      eye.setAttribute('aria-pressed', String(shown));
    }
    painters.push(() => {
      if (field.secret && shownNow !== !!entry.shown[field.id]) shownNow = build();
      const value = entry.values[field.id] || '';
      if (control.value !== value) control.value = value;
      paintEye();
    });
  }

  // ---- where it is kept and what uses it
  const facts = make(doc, 'dl', 'nq-facts nq-secret-facts', form);
  const fact = (label, fill) => {
    const row = make(doc, 'div', '', facts);
    make(doc, 'dt', '', row, label);
    fill(make(doc, 'dd', '', row));
  };
  fact('Saved as', dd => make(doc, 'code', 'nq-secret-name', dd, secret.name));
  fact('Used by', dd => { dd.textContent = secret.used_by; });

  make(doc, 'p', 'next-question-prompt', form, 'For questions, ask in chat without sharing credentials. Enter secrets only here.');

  // ---- the decline, answered at once
  const chips = make(doc, 'div', 'nq-chips nq-secret-chips', form);
  for (const option of model.rawOptions(item.notification)) {
    const chip = make(doc, 'button', 'nq-chip', chips, option.label);
    chip.type = 'button';
    chip.dataset.optionValue = String(option.value);
    chip.addEventListener('click', () => {
      if (entry.saving) return;
      api.forgetSecret(item.id);
      void api.send(item, false, model.optionAnswer(item.notification, option.value));
    });
  }

  const error = make(doc, 'p', 'nq-feedback-error nq-secret-error', form);
  error.setAttribute('role', 'alert');
  painters.push(() => {
    error.hidden = !entry.error;
    error.textContent = entry.error || '';
  });

  function save() {
    if (entry.saving || !model.secretValues(card, entry.values)) return;
    void api.saveSecret(item, card);
  }

  return {
    // The footer's buttons: Skip, and Save with the lock, disabled until every field has a value.
    footer(button) {
      button('Skip', 'next-question-skip', () => {
        if (entry.saving) return;
        api.forgetSecret(item.id);
        void api.send(item, true);
      });
      const saveButton = button('', 'next-question-send nq-primary nq-secret-save', save);
      saveButton.append(icon(doc, 'lock', 13, 2.4), make(doc, 'span', '', null, entry.saving ? 'Saving…' : 'Save'));
      return saveButton;
    },
    footerKey: () => (entry.saving ? 'saving' : 'idle'),
    saveDisabled: () => entry.saving || !model.secretValues(card, entry.values),
    // While Save is in flight the whole card is inactive, so it cannot also be skipped, declined or sent to Later.
    busy: () => entry.saving,
    paint() { for (const painter of painters) painter(); },
  };
}

module.exports = { mountSecret };
