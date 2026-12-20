'use strict';
const { createThreadOpening, validThreadOpening } = require('../../pentacle-chat-core/src/services/threadRecord.ts');

function threadOpeningView({ doc, env, cc, namespace, store, checkScope, refresh }) {
  const key = JSON.stringify(['public-opening-v2', namespace]);
  const service = createThreadOpening({
    nextId: () => env.crypto.randomUUID(), online: () => env.navigator?.onLine !== false,
    update: change => store.transact(async tx => {
      const previous = (await tx.get(key)) ?? { draft: '' };
      if (!validThreadOpening(previous)) throw new Error('Opening unavailable');
      const next = change(previous);
      if (next !== previous) await tx.put(key, next);
      return next;
    }),
    async transport(frame) {
      await checkScope();
      if ('original_request_id' in frame) return cc.threadStartStatus(namespace, frame.original_request_id, frame.request_id);
      return cc.threadStart(namespace, frame);
    },
  });
  let enabled = false, ready = false, busy = false, expanded = false, pending;
  const node = doc.createElement('div'), box = doc.createElement('textarea'), note = doc.createElement('span');
  const open = doc.createElement('button'), action = doc.createElement('button');
  node.hidden = true; node.className = 'threads-compose';
  box.setAttribute('aria-label', 'First message'); box.placeholder = 'First message in a public thread';
  open.type = action.type = 'button'; open.textContent = 'New thread';
  note.className = 'threads-compose-note'; note.setAttribute('role', 'status');
  node.append(open, box, note, action);
  function render() {
    node.hidden = !ready || (!enabled && !pending && !note.textContent);
    open.hidden = !enabled || expanded || !!pending;
    box.hidden = !expanded || !enabled;
    action.hidden = !pending && box.hidden;
    action.textContent = !pending ? 'Send' : pending.state === 'failed' ? 'Retry' : 'Check status';
    action.disabled = busy || (pending ? pending.state === 'failed' && !enabled : !enabled || !box.value.trim());
  }
  open.onclick = () => { expanded = true; render(); box.focus(); };
  const failed = () => { note.textContent = 'Could not access the saved draft.'; render(); };
  box.oninput = () => { void service.edit(box.value).catch(failed); render(); };
  async function run() {
    if (busy) return;
    const input = box.value, original = pending;
    busy = true; note.textContent = 'Sending'; render();
    try {
      const result = original?.state === 'sending' ? await service.check(original.request_id)
        : await service.submit(original?.input ?? input, original?.request_id);
      pending = result.saved.pending;
      if (!original && box.value === input) box.value = result.saved.draft;
      note.textContent = result.threadId ? 'Sent' : pending?.state === 'failed' ? 'Failed' : 'Sending';
      if (result.threadId) { expanded = !!box.value; await refresh(); }
    } catch { failed(); }
    finally { busy = false; render(); }
  }
  action.onclick = run;
  return { node, enable(value) { enabled = value; render(); }, async restore() {
    try {
      const saved = await service.load();
      ready = true;
      box.value = saved.draft; expanded = !!box.value;
      pending = saved.pending;
      if (pending?.state === 'sending') void run();
      if (pending?.state === 'failed') note.textContent = 'Failed';
      render();
    } catch { failed(); }
  } };
}
module.exports = { threadOpeningView };
