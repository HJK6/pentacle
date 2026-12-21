'use strict';

const { createThreadShellBoundary } = require('./thread_shell_boundary');
const { mountThreadPanel } = require('./thread_panel');

// Keep the first accepted namespace pinned for the shell lifetime. Selection,
// scope invalidation and DOM teardown belong only to the current opening.
function createThreadPopover(cc) {
  let namespace;
  return function mount(popover, options) {
    const { env, onReady, onClose } = options;
    const doc = popover.ownerDocument;
    const root = doc.createElement('div');
    let disposed = false, control;
    const current = () => !disposed && root.parentNode === popover;
    const boundary = createThreadShellBoundary({ async readScope() {
      const scope = await cc.threadScopeGet?.();
      if (!current() || !scope || (namespace && namespace !== scope.namespace)) return null;
      // The bridge checks the socket epoch and namespace before returning.
      // Pin it before storage or history can suspend this mount.
      namespace = scope.namespace;
      return scope;
    } });
    function message(text) {
      const line = doc.createElement('p');
      line.className = 'threads-empty';
      line.setAttribute('role', 'status');
      line.textContent = text;
      return line;
    }
    async function copyMessage(event) {
      const button = event.target.closest('.slot-chat-copy-btn');
      if (!button || !current() || !root.contains(button)) return;
      let feedback = 'Copied';
      try { await env.navigator.clipboard.writeText(button.dataset.copyText || ''); }
      catch { feedback = 'Copy failed'; }
      if (!current() || !root.contains(button)) return;
      button.textContent = feedback;
      env.setTimeout(() => {
        if (current() && root.contains(button)) button.textContent = 'Copy';
      }, 1200);
    }
    function destroy() {
      if (disposed) return;
      disposed = true;
      root.removeEventListener('click', copyMessage);
      boundary.invalidate();
      root.remove();
      control?.destroy();
    }
    function unavailable() {
      if (!current()) return;
      destroy();
      popover.replaceChildren(message('Threads unavailable.'));
    }
    root.append(message('Loading threads…'));
    root.addEventListener('click', copyMessage);
    popover.replaceChildren(root);
    void mountThreadPanel(root, { ...options, cc, boundary, onScopeLost: unavailable,
      onClose: () => { if (current()) onClose?.(); },
    }).then(panel => {
      if (!current()) { panel.destroy(); return; }
      control = panel;
      onReady?.();
    }).catch(unavailable);
    return { destroy };
  };
}
// Keep home history in place. A destination is chosen in the existing scoped
// Threads view, which also owns opening drafts and original-ID recovery.
function mountThreadHome(host, openThreads) {
  const button = host.ownerDocument.createElement('button');
  button.type = 'button';
  button.className = 'thread-home';
  button.textContent = 'Open Threads';
  button.onclick = openThreads;
  host.appendChild(button);
  return { focus: () => button.focus(), dispose: () => button.remove() };
}

module.exports = { createThreadPopover, mountThreadHome };
