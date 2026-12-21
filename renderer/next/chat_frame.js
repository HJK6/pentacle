'use strict';

// Chat and Threads share the visible conversation. Session controls, transport
// and the choice of which messages may be sent belong to the respective owner.
function mountChatFrame(card, { icons, subject = 'chat', onSwitch, onFullScreen, onClose, leading, tools = [] }) {
  const node = (parent, tag, cls) => {
    const el = card.ownerDocument.createElement(tag);
    el.className = cls;
    parent.append(el);
    return el;
  };
  const action = (parent, cls, label, icon, handler) => {
    const button = node(parent, 'button', cls);
    button.type = 'button';
    button.title = label;
    button.setAttribute('aria-label', label);
    if (icon) button.innerHTML = icon;
    button.addEventListener('click', handler);
    return button;
  };
  const head = node(card, 'header', 'card-head');
  head.setAttribute('data-grab', '');
  if (leading) head.append(leading);
  const heading = node(head, 'div', 'card-title');
  const titleRow = node(heading, 'div', 'next-chat-title-row');
  const title = action(titleRow, 'next-chat-title', 'Switch ' + subject, '', onSwitch);
  title.setAttribute('aria-expanded', 'false');
  title.setAttribute('aria-controls', 'next-workspace-popover');
  const titleName = node(title, 'span', '');
  node(title, 'i', 'next-title-chevron').setAttribute('aria-hidden', 'true');
  const subtitle = node(heading, 'div', 'next-chat-model');
  subtitle.hidden = true;
  head.append(...tools);
  const fullButton = action(head, 'icon-button fullscreen', 'Full screen', icons?.full, onFullScreen);
  const closeButton = action(head, 'icon-button', 'Close', icons?.close, onClose);
  const body = node(card, 'div', 'thread');
  const inner = node(body, 'div', 'thread-inner');
  const composerMount = node(card, 'div', 'composer-host');
  return { head, heading, titleRow, title, titleName, subtitle, fullButton, closeButton, body, inner, composerMount };
}

function setChatFullScreen(button, icons, solo) {
  button.title = solo ? 'Leave full screen' : 'Full screen';
  button.setAttribute('aria-label', button.title);
  button.innerHTML = solo ? icons.unfull : icons.full;
}

if (typeof module !== 'undefined') module.exports = { mountChatFrame, setChatFullScreen };
else window.mountChatFrame = mountChatFrame;
