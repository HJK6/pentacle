'use strict';
const { mountWorkingRow, formatElapsed } = require('./chat_status');

// The same delivery row is used for a saved input or opening that needs an
// operator action. Actions are supplied by the owning scoped conversation.
function mountDeliveryRow(host, { id, text, heading = '', detail = '', label = '', action, disabled = false }) {
  const doc = host.ownerDocument;
  const row = doc.createElement('div'); row.className = 'thread-recovery-card';
  if (id) row.dataset.threadRequestId = id;
  const copy = doc.createElement('div'); copy.className = 'thread-recovery-copy';
  const message = doc.createElement('span'); message.textContent = text;
  const state = doc.createElement('b'), description = doc.createElement('span');
  const button = doc.createElement('button'); button.type = 'button'; button.disabled = disabled;
  if (action) button.addEventListener('click', action);
  copy.append(message, state, description); row.append(copy, button); host.append(row);
  function update({ heading = '', detail = '', label = '' }) {
    state.textContent = heading; description.textContent = detail;
    state.hidden = !heading; description.hidden = !detail;
    button.textContent = label; button.hidden = !label;
  }
  update({ heading, detail, label });
  return { row, button, update };
}

function mountDeliveryWorking(host, env) {
  const show = mountWorkingRow(host);
  let timer, current;
  return { update(id) {
    if (current === id) return;
    current = id; env.clearInterval(timer);
    if (!id) { show(false, ''); return; }
    const start = Date.now();
    const tick = () => show(true, formatElapsed(Date.now() - start));
    tick(); timer = env.setInterval(tick, 1000);
  }, dispose() { env.clearInterval(timer); show.dispose(); } };
}
module.exports = { mountDeliveryRow, mountDeliveryWorking };
