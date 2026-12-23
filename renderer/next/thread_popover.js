'use strict';

const { createThreadShellBoundary } = require('./thread_shell_boundary');
const { mountThreadPanel } = require('./thread_panel');
const { createFilingFreshness } = require('./thread_filing');

// Keep the first accepted namespace pinned for the shell lifetime. Selection,
// scope invalidation and DOM teardown belong only to the current opening.
function createThreadPopover(cc) {
  let namespace, filingScope, filings, browseState;
  function filingsFor({ scope, connectionGeneration }) {
    const key = JSON.stringify([scope, connectionGeneration]);
    if (key !== filingScope) { filingScope = key; filings = createFilingFreshness(); browseState = {}; }
    return filings;
  }
  return function mount(popover, options) {
    const { env, onReady, onClose } = options;
    const doc = popover.ownerDocument;
    const root = doc.createElement('div');
    let disposed = false, control;
    let host = popover;
    const current = () => !disposed && root.parentNode === host;
    const handle = { destroy, moveTo(destination) {
      host = destination;
      host.replaceChildren(root);
    }, invalidateFiling(id) { control?.invalidateFiling(id); }, getNamespace: () => boundary.current().scope };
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
      control?.destroy();
      root.remove();
    }
    function unavailable() {
      if (!current()) return;
      destroy();
      if (host === popover) popover.replaceChildren(message('Threads unavailable.'));
      else onClose?.();
    }
    root.append(message('Loading threads…'));
    root.addEventListener('click', copyMessage);
    popover.replaceChildren(root);
    void mountThreadPanel(root, { ...options, cc, boundary, filingsFor, browseStateFor: initial => { filingsFor(initial); return browseState; }, onScopeLost: unavailable,
      onClose: () => { if (current()) onClose?.(); },
      onNavigate: (id, picker, browseChoice) => { if (current()) options.onNavigate?.(handle, id, picker, browseChoice); },
      onRevoke: id => { if (current()) options.onRevoke?.(handle, id); },
      onBinding: (id, chat, receipts) => { if (current()) options.onBinding?.(handle, id, chat, receipts); },
      onSummary: (id, model, actions) => { if (current()) options.onSummary?.(handle, id, model, actions); },
      onFiling: (id, hue) => current() ? options.onFiling?.(handle, id, hue) : 'neutral',
    }).then(panel => {
      if (!current()) { panel.destroy(); return; }
      control = panel;
      onReady?.();
    }).catch(unavailable);
    return handle;
  };
}

module.exports = { createThreadPopover };
