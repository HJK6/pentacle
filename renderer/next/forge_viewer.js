'use strict';

function createForgeViewer(root, { embedded = false, onNavigate, onFullScreen, onClose }) {
  const document = root.ownerDocument;
  const bar = document.createElement('header');
  bar.className = 'forge-bar';
  if (!embedded) bar.dataset.grab = 'dash';
  const title = document.createElement('strong');
  title.textContent = 'Forge';
  bar.append(title);

  function action(label, className, symbol, click) {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'icon-button ' + className;
    button.setAttribute('aria-label', label);
    button.title = label;
    button.textContent = symbol;
    button.addEventListener('click', click);
    bar.append(button);
    return button;
  }

  const full = embedded ? null : action('Full screen', 'fullscreen forge-full', '⤢', onFullScreen);
  if (!embedded) action('Close', 'forge-close', '×', onClose);
  root.append(bar);

  return {
    open(target) { onNavigate(target); },
    close() {},
    handleKey() { return false; },
    setFullScreen(active) {
      if (!full) return;
      full.title = active ? 'Leave full screen' : 'Full screen';
      full.setAttribute('aria-label', full.title);
      full.setAttribute('aria-pressed', String(active));
    },
  };
}

module.exports = { createForgeViewer };
