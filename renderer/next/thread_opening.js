'use strict';
const { createThreadOpening, validThreadOpening } = require('../../pentacle-chat-core/src/services/threadRecord.ts');

function threadOpeningView({ doc, env, cc, namespace, store, checkScope, refresh }) {
  const key = JSON.stringify(['public-opening-v2', namespace]);
  const service = createThreadOpening({
    nextId: () => env.crypto.randomUUID(), online: () => enabled && !disposed && env.navigator?.onLine !== false,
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
  let timer, disposed = false;
  let source, enabled = false, ready = false, busy = false, expanded = false, pending, refused = [];
  const drafts = doc.createElement('div');
  drafts.className = 'thread-recovery';
  const node = doc.createElement('div'), box = doc.createElement('textarea'), note = doc.createElement('span');
  const open = doc.createElement('button'), action = doc.createElement('button');
  node.hidden = true; node.className = 'threads-compose';
  box.setAttribute('aria-label', 'First message'); box.placeholder = 'First message in a public thread';
  open.type = action.type = 'button'; open.textContent = 'New thread';
  note.className = 'threads-compose-note'; note.setAttribute('role', 'status');
  const unlink = doc.createElement('button');
  unlink.type = 'button'; unlink.textContent = 'Remove link';
  node.append(open, unlink, box, note, action, drafts);
  function render() {
    node.hidden = !ready || (!enabled && !pending && !refused.length && !note.textContent);
    unlink.hidden = !source; unlink.disabled = busy;
    box.placeholder = source ? 'First message in a linked thread' : 'First message in a public thread';
    open.hidden = !enabled || expanded || !!pending;
    box.hidden = !expanded || !enabled;
    action.hidden = !pending && box.hidden;
    action.textContent = !pending ? 'Send' : pending.state === 'failed' ? 'Retry' : 'Check status';
    action.disabled = busy || (pending ? pending.state === 'failed' && !enabled : !enabled || !box.value.trim());
    drafts.replaceChildren();
    for (const item of refused) {
      const body = doc.createElement('p'), resume = doc.createElement('button');
      body.textContent = 'Draft · ' + item.input;
      body.style.whiteSpace = 'pre-wrap';
      resume.type = 'button'; resume.textContent = 'Resume';
      resume.disabled = busy || !enabled || !!pending || !!box.value || !!source;
      resume.onclick = async () => {
        busy = true; box.readOnly = true; render();
        try {
          const saved = await service.resume(item.request_id);
          source = saved.linked_from; refused = saved.refused ?? []; box.value = saved.draft; expanded = true; note.textContent = '';
        } catch { failed(); }
        finally { box.readOnly = false; busy = false; render(); box.focus(); }
      };
      drafts.append(body, resume);
    }
  }
  open.onclick = () => { expanded = true; render(); box.focus(); };
  const failed = () => { note.textContent = 'Could not access the saved draft.'; render(); };
  box.oninput = () => { void service.edit(box.value).catch(failed); render(); };
  async function run(explicit = false) {
    if (busy || disposed) return;
    env.clearTimeout(timer);
    const input = box.value, original = pending;
    busy = true; note.textContent = 'Sending'; render();
    try {
      const result = original?.state === 'sending' ? await service.check(original.request_id)
        : await service.submit(original?.input ?? input, original?.request_id, undefined, source);
      pending = result.saved.pending; source = result.saved.linked_from;
      refused = result.saved.refused ?? [];
      if (!original && box.value === input) box.value = result.saved.draft;
      note.textContent = result.threadId ? 'Sent' : pending?.state === 'failed' ? 'Failed' : pending ? 'Sending' : '';
      if (result.threadId) {
        expanded = !!box.value;
        await refresh(explicit && !expanded ? result.threadId : null);
      }
    } catch { failed(); }
    finally {
      busy = false; render();
      if (!disposed && pending?.state === 'sending' && enabled) timer = env.setTimeout(run, 5000);
    }
  }
  async function setSource(id) {
    if (!enabled || !ready || busy || pending || disposed) return false;
    try {
      const saved = await service.setSource(id);
      source = saved.linked_from; expanded = true; render();
      return true;
    } catch { return false; }
  }
  unlink.onclick = () => setSource();
  action.onclick = () => run(true);
  return { node, setSource, canLink: () => ready && enabled && !busy && !pending && !box.value && !source, dispose() { disposed = true; env.clearTimeout(timer); }, enable(value) { enabled = value; render(); }, async restore() {
    try {
      const saved = await service.load();
      ready = true;
      source = saved.linked_from; box.value = saved.draft; expanded = !!box.value || !!source;
      pending = saved.pending;
      refused = saved.refused ?? [];
      if (pending?.state === 'sending') void run();
      if (pending?.state === 'failed') note.textContent = 'Failed';
      render();
    } catch { failed(); }
  } };
}
module.exports = { threadOpeningView };
