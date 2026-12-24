'use strict';

const LOAD_TIMEOUT_MS = 60 * 1000;

// Loads the terminal's script and style when the first terminal opens. build-web.js names both
// files by their content and fills the names in here, so after a release an open page gets the
// same files or none, never another version. A failed load is forgotten: the next open asks again.
function createTerminalLibrary(env, { files = null, onFailure = () => {} } = {}) {
  let pending = null;

  function request() {
    const { script: src, style: href } = files || { script: TERMINAL_SCRIPT, style: TERMINAL_STYLE };
    const style = env.document.createElement('link'), script = env.document.createElement('script');
    let timer;
    // A script that comes after its try was given up must not vouch for this one.
    env.PentacleTerminal = undefined;
    const loaded = [style, script].map(tag => new Promise((resolve, reject) => { tag.onload = resolve; tag.onerror = reject; }));
    const late = new Promise((resolve, reject) => { timer = env.setTimeout(reject, LOAD_TIMEOUT_MS); });
    style.rel = 'stylesheet'; style.href = href;
    script.src = src;
    // First, so that the page's own styles keep winning over the library's.
    env.document.head.prepend(style);
    env.document.head.append(script);
    return Promise.race([Promise.all(loaded), late]).then(() => {
      // An expired sign-in answers with the login page, which loads but defines nothing.
      if (!env.PentacleTerminal) throw new Error('No terminal library');
      return env.PentacleTerminal;
    }).catch(() => {
      style.remove(); script.remove();
      throw new Error('Unable to open terminal');
    }).finally(() => env.clearTimeout(timer));
  }

  return {
    load() {
      if (!pending) {
        pending = request();
        pending.catch(() => { pending = null; onFailure(); });
      }
      return pending;
    },
  };
}

// An unseen field over the mount takes what is typed until the terminal can, then hands it over.
function holdTyping(mount) {
  const doc = mount.ownerDocument, field = doc.createElement('textarea');
  field.className = 'terminal-waiting';
  for (const [name, value] of [['aria-label', 'Terminal'], ['autocorrect', 'off'], ['autocapitalize', 'off'], ['spellcheck', 'false']]) field.setAttribute(name, value);
  // A paste before the terminal is attached does nothing, as in the terminal itself.
  field.addEventListener('beforeinput', event => { if (/^insertFrom(Paste|Drop)/.test(event.inputType)) event.preventDefault(); });
  mount.append(field);
  return {
    remove() { field.remove(); },
    release(write, focus) {
      const focused = doc.activeElement === field;
      field.remove();
      if (field.value) write(field.value.replace(/\n/g, '\r'));
      if (focused) focus();
    },
  };
}

module.exports = { createTerminalLibrary, holdTyping, LOAD_TIMEOUT_MS };
