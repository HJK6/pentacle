'use strict';

const {
  QUESTION_SNOOZE_PRESETS,
  questionLaterMessage,
  questionSnoozeSupported,
} = require('../../pentacle-chat-core/src/services/questionSnooze.ts');

function createQuestionLater({ document, cc, sendLaterMessage, retryLaterMessage, laterMessageState, redraw }) {
  const states = new Map();

  function stateFor(id) {
    if (!states.has(id)) states.set(id, { mode: null, draft: '', sendId: '', sending: false, error: '' });
    return states.get(id);
  }

  function button(parent, label, activate) {
    const control = document.createElement('button');
    control.type = 'button';
    control.className = 'next-question-retry';
    control.textContent = label;
    control.addEventListener('click', activate);
    parent.appendChild(control);
    return control;
  }

  function setDisabled(control, disabled) {
    control.dataset.laterDisabled = String(disabled);
    control.disabled = disabled;
  }

  function canRetry(status) {
    return ['failed', 'indeterminate'].includes(status?.status);
  }

  async function snooze(item, until) {
    const state = stateFor(item.id);
    if (state.sending) return;
    state.sending = true;
    state.error = '';
    redraw();
    try {
      const result = await cc.promptSnooze({ question_id: item.id, until });
      if (!result?.ok) throw new Error(result?.error || 'Could not update the return time.');
      state.mode = null;
    } catch (error) {
      state.error = error?.message || 'Could not update the return time.';
    } finally {
      state.sending = false;
      redraw();
    }
  }

  function send(item, state) {
    if (state.sending || !state.draft.trim()) return;
    if (state.sendId && !canRetry(laterMessageState?.(state.sendId))) return;
    state.error = '';
    try {
      if (state.sendId) {
        if (!retryLaterMessage?.(state.sendId)) throw new Error('Message could not be sent.');
      } else {
        state.sendId = sendLaterMessage?.(questionLaterMessage(item.id, item.title, state.draft)) || '';
        if (!state.sendId) throw new Error('Message could not be sent.');
      }
    } catch (error) {
      state.error = error?.message || 'Message could not be sent.';
    }
    redraw();
  }

  function mount(form, actions, item, isLater) {
    if (!item.id || !questionSnoozeSupported(item.notification?.question) || typeof cc.promptSnooze !== 'function') return;
    const state = stateFor(item.id);
    const sendStatus = state.sendId ? laterMessageState?.(state.sendId) : null;
    const later = button(actions, 'Later', () => {
      state.mode = state.mode ? null : state.sendId && sendStatus?.status !== 'sent' ? 'custom' : 'presets';
      if (sendStatus?.status === 'sent') {
        state.sendId = '';
        state.draft = '';
      }
      state.error = '';
      redraw();
    });
    later.setAttribute('aria-expanded', String(!!state.mode));
    setDisabled(later, state.sending);
    if (isLater) {
      const bringBack = button(actions, 'Bring back now', () => { void snooze(item, null); });
      setDisabled(bringBack, state.sending);
    }

    const error = state.error || sendStatus?.error;
    if (!state.mode && !error) return;
    const panel = document.createElement('div');
    panel.className = 'next-question-later';
    form.appendChild(panel);

    if (state.mode === 'presets') {
      const presets = document.createElement('div');
      presets.className = 'next-question-actions';
      panel.appendChild(presets);
      for (const { label, durationMs } of QUESTION_SNOOZE_PRESETS) {
        setDisabled(button(presets, label, () => { void snooze(item, new Date(Date.now() + durationMs).toISOString()); }), state.sending);
      }
      setDisabled(button(presets, 'Something else', () => { state.mode = 'custom'; redraw(); }), state.sending);
    } else if (state.mode === 'custom' && sendStatus?.status !== 'sent') {
      const input = document.createElement('textarea');
      input.className = 'next-question-own';
      input.placeholder = 'When should this question return?';
      input.setAttribute('aria-label', input.placeholder);
      input.rows = 2;
      input.value = state.draft;
      input.readOnly = !!state.sendId;
      panel.appendChild(input);
      const retry = canRetry(sendStatus);
      const waiting = !!state.sendId && !retry;
      const label = retry || (!state.sendId && error) ? 'Retry' : waiting ? 'Sending…' : 'Send to front desk';
      const submit = button(panel, label, () => send(item, state));
      setDisabled(submit, state.sending || waiting || !state.draft.trim());
      input.addEventListener('input', () => {
        if (input.disabled || input.readOnly) return;
        state.draft = input.value;
        setDisabled(submit, state.sending || waiting || !state.draft.trim());
      });
    }
    if (sendStatus?.status === 'sent' && state.mode === 'custom') {
      const message = document.createElement('p');
      message.setAttribute('role', 'status');
      message.textContent = 'Message sent';
      panel.appendChild(message);
    }
    if (error) {
      const message = document.createElement('p');
      message.setAttribute('role', 'alert');
      message.textContent = error;
      panel.appendChild(message);
    }
  }

  return { mount };
}

module.exports = { createQuestionLater };
