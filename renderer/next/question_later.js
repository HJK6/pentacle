'use strict';

const {
  QUESTION_SNOOZE_PRESETS,
  questionLaterDraft,
  questionLaterMessage,
  questionSnoozeSupported,
} = require('../../pentacle-chat-core/src/services/questionSnooze.ts');

function createQuestionLater({ document, cc, threadHome = () => false, openThreads,
  protectedHome = () => false, openHomeDiscussion,
  sendLaterMessage, retryLaterMessage, laterMessageState, redraw, onSnoozed, isBusy = () => false, now = () => Date.now() }) {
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
    if (state.sending || isBusy(item.id)) return;
    state.sending = true;
    state.error = '';
    redraw();
    try {
      const result = await cc.promptSnooze({ question_id: item.id, until });
      if (!result?.ok) throw new Error(result?.error || 'Could not update the return time.');
      state.mode = null;
      onSnoozed?.(item, until);
    } catch (error) {
      state.error = error?.message || 'Could not update the return time.';
    } finally {
      state.sending = false;
      redraw();
    }
  }

  function send(item, state) {
    if (threadHome() || state.sending || !state.draft.trim()) return;
    if (state.sendId && !canRetry(laterMessageState?.(state.sendId))) return;
    state.error = '';
    try {
      if (state.sendId) {
        if (!retryLaterMessage?.(state.sendId)) throw new Error('Message could not be sent.');
      } else {
        // The agent gets its own words back: the title as asked, not as drawn in the device zone.
        const asked = String(item.notification?.title || item.notification?.question?.title || '').trim() || item.title;
        state.sendId = sendLaterMessage?.(questionLaterMessage(item.id, asked, state.draft)) || '';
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
    const home = protectedHome() && item.notification?.question?.assistant_home === true;
    const openDiscussion = () => {
      if (state.sendId) return;
      if (openHomeDiscussion?.(questionLaterDraft(item.id, state.draft)) === false) return;
      state.mode = null;
      state.draft = '';
      redraw();
    };
    // A secret entry card keeps the presets but not "Something else", whose typed words go to the front desk.
    const typedAllowed = item.notification?.question?.card?.subkind !== 'secret';
    if (!typedAllowed && state.mode === 'custom') state.mode = 'presets';
    const sendStatus = state.sendId ? laterMessageState?.(state.sendId) : null;
    const later = button(actions, 'Later', () => {
      if (isBusy(item.id)) return;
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
      if (typedAllowed) {
        const choice = home ? button(presets, 'Open Assistant', openDiscussion)
          : threadHome() ? button(presets, 'Open Threads', openThreads)
          : button(presets, 'Something else', () => { state.mode = 'custom'; redraw(); });
        setDisabled(choice, state.sending);
      }
    } else if (state.mode === 'custom' && sendStatus?.status !== 'sent') {
      const input = document.createElement('textarea');
      input.className = 'next-question-own';
      input.placeholder = 'When should this question return?';
      input.setAttribute('aria-label', input.placeholder);
      input.rows = 2;
      input.value = state.draft;
      input.readOnly = !!state.sendId || threadHome();
      panel.appendChild(input);
      if (threadHome()) {
        if (home) button(panel, 'Open Assistant', openDiscussion);
        else button(panel, 'Open Threads', openThreads);
        return;
      }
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

  // The designed row of an action card: it replaces the Later control and snoozes with nothing else sent.
  function laterChoices() {
    const at = new Date(now());
    const choices = [{ label: 'In 1 hour', at: new Date(at.getTime() + 60 * 60 * 1000) }];
    if (at.getHours() < 20) choices.push({ label: 'Tonight', at: new Date(at.getFullYear(), at.getMonth(), at.getDate(), 21, 0, 0, 0) });
    const morning = new Date(at.getFullYear(), at.getMonth(), at.getDate() + 1, 8, 0, 0, 0);
    choices.push({ label: 'Tomorrow morning', at: morning });
    return choices;
  }

  function localInput(date) {
    const two = value => String(value).padStart(2, '0');
    return `${date.getFullYear()}-${two(date.getMonth() + 1)}-${two(date.getDate())}T${two(date.getHours())}:${two(date.getMinutes())}`;
  }

  // An action card shows the designed row in place of today's control, so from Later it needs its own way back.
  function mountBringBack(actions, item) {
    if (!item.id || !questionSnoozeSupported(item.notification?.question) || typeof cc.promptSnooze !== 'function') return;
    const state = stateFor(item.id);
    setDisabled(button(actions, 'Bring back now', () => { void snooze(item, null); }), state.sending);
  }

  function mountRow(parent, item) {
    if (!item.id || !questionSnoozeSupported(item.notification?.question) || typeof cc.promptSnooze !== 'function') return;
    const state = stateFor(item.id);
    const row = document.createElement('div');
    row.className = 'nq-later';
    row.dataset.testid = 'next-question-later-row';
    const label = document.createElement('span');
    label.className = 'nq-label';
    label.textContent = 'Or do it later';
    row.appendChild(label);
    const chips = document.createElement('div');
    chips.className = 'nq-chips';
    row.appendChild(chips);
    const chip = (text, activate) => {
      const control = document.createElement('button');
      control.type = 'button';
      control.className = 'nq-chip';
      control.textContent = text;
      control.disabled = state.sending;
      control.dataset.laterDisabled = String(state.sending);
      control.addEventListener('click', activate);
      chips.appendChild(control);
      return control;
    };
    for (const choice of laterChoices()) chip(choice.label, () => { void snooze(item, choice.at.toISOString()); });
    chip('Pick a time', () => { state.picking = !state.picking; redraw(); });
    if (state.picking) {
      const picker = document.createElement('div');
      picker.className = 'nq-later-picker';
      const input = document.createElement('input');
      input.type = 'datetime-local';
      input.setAttribute('aria-label', 'Return time');
      input.min = localInput(new Date(now()));
      input.value = state.pick || '';
      const set = document.createElement('button');
      set.type = 'button';
      set.className = 'nq-chip nq-set';
      set.textContent = 'Set';
      const ready = () => {
        const picked = Date.parse(input.value);
        return Number.isFinite(picked) && picked > now();
      };
      set.disabled = !ready();
      set.dataset.laterDisabled = String(!ready());
      input.addEventListener('input', () => {
        state.pick = input.value;
        set.disabled = !ready();
        set.dataset.laterDisabled = String(!ready());
      });
      set.addEventListener('click', () => {
        if (!ready()) return;
        state.picking = false;
        void snooze(item, new Date(input.value).toISOString());
      });
      picker.append(input, set);
      row.appendChild(picker);
    }
    if (state.error) {
      const message = document.createElement('p');
      message.setAttribute('role', 'alert');
      message.textContent = state.error;
      row.appendChild(message);
    }
    parent.appendChild(row);
  }

  return { mount, mountRow, mountBringBack, snooze };
}

module.exports = { createQuestionLater };
