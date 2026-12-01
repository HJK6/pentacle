'use strict';

const COPY_ICON = '<svg width="16" height="16" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true"><path d="M4 2a2 2 0 0 1 2-2h6a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V2zm2-1a1 1 0 0 0-1 1v8a1 1 0 0 0 1 1h6a1 1 0 0 0 1-1V2a1 1 0 0 0-1-1H6z"/><path d="M2 5a2 2 0 0 0-2 2v7a2 2 0 0 0 2 2h6a2 2 0 0 0 2-2v-1H9v1a1 1 0 0 1-1 1H2a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h1V5H2z"/></svg>';
const CHECK_ICON = '<svg width="16" height="16" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true"><path d="M13.485 1.929a.75.75 0 0 1 .086 1.057l-6.5 8a.75.75 0 0 1-1.117.06l-3-3a.75.75 0 1 1 1.06-1.06l2.41 2.41 5.95-7.32a.75.75 0 0 1 1.111-.147z"/></svg>';
const ERROR_ICON = '<svg width="16" height="16" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true"><path d="M8 1a7 7 0 1 0 0 14A7 7 0 0 0 8 1zm0 3a.8.8 0 0 1 .8.8v4a.8.8 0 0 1-1.6 0v-4A.8.8 0 0 1 8 4zm0 7.2a1 1 0 1 1 0 2 1 1 0 0 1 0-2z"/></svg>';

function mountCopyAgentIdButton({ button, getStreamId, writeText, setTimeoutFn = setTimeout, clearTimeoutFn = clearTimeout }) {
  const element = button('Copy agent ID', COPY_ICON, 'icon-button next-copy-agent-id');
  element.hidden = true;
  element.setAttribute('aria-live', 'polite');
  element.setAttribute('aria-atomic', 'true');

  let streamId = '';
  let generation = 0;
  let resetTimer = null;

  function clearResetTimer() {
    if (resetTimer !== null) clearTimeoutFn(resetTimer);
    resetTimer = null;
  }

  function show(state, label) {
    element.classList.remove('is-copy-pending', 'is-copied', 'is-copy-failed');
    if (state) element.classList.add(state);
    element.innerHTML = state === 'is-copied' ? CHECK_ICON : state === 'is-copy-failed' ? ERROR_ICON : COPY_ICON;
    element.setAttribute('aria-label', label);
    element.title = label;
    element.removeAttribute('aria-busy');
  }

  function setStreamId(next) {
    const value = typeof next === 'string' ? next : '';
    if (value === streamId) return;
    streamId = value;
    generation++;
    clearResetTimer();
    element.hidden = !value;
    show('', 'Copy agent ID');
  }

  async function copy() {
    const selected = typeof getStreamId === 'function' ? getStreamId() : '';
    const value = typeof selected === 'string' ? selected : '';
    if (!value) {
      setStreamId('');
      return false;
    }
    setStreamId(value);
    clearResetTimer();
    const current = ++generation;
    element.classList.remove('is-copied', 'is-copy-failed');
    element.classList.add('is-copy-pending');
    element.setAttribute('aria-busy', 'true');
    try {
      if (typeof writeText !== 'function') throw new Error('Clipboard is unavailable');
      const result = await writeText(value);
      if (result === false) throw new Error('Clipboard write was refused');
    } catch {
      if (current !== generation || getStreamId() !== value) return false;
      show('is-copy-failed', 'Could not copy agent ID. Try again');
      return false;
    }
    if (current !== generation || getStreamId() !== value) return false;
    show('is-copied', 'Agent ID copied');
    resetTimer = setTimeoutFn(() => {
      resetTimer = null;
      if (current !== generation || getStreamId() !== value) return;
      show('', 'Copy agent ID');
    }, 1200);
    return true;
  }

  element.addEventListener('click', () => { void copy(); });
  return {
    element,
    setStreamId,
    copy,
    dispose() {
      generation++;
      clearResetTimer();
      element.remove();
    },
  };
}

module.exports = { mountCopyAgentIdButton };
