'use strict';
const { mountComposer } = require('./composer');
const { createThreadOpening, validThreadOpening } = require('../../pentacle-chat-core/src/services/threadRecord.ts');

function threadOpeningView({ doc, env, cc, media, namespace, store, checkScope, refresh, onNew, recorderOptions }) {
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
  let picker = false, source, enabled = false, ready = false, busy = false, expanded = false, pending, refused = [];
  const drafts = doc.createElement('div');
  drafts.className = 'thread-recovery';
  const node = doc.createElement('div'), host = doc.createElement('div'), note = doc.createElement('span');
  let editor, canMedia = false, box = { value: '' }, savedImages;
  function editFirst() {
    if (editor) return;
    editor = mountComposer({ host, cc: media, env, recorderOptions, streamId: 'thread:opening',
      submitText: text => run(true, text),
      submitMedia: canMedia ? (text, media, id, consume) => run(true, text, media, consume) : undefined,
      onImagesChanged() { void service.edit(box.value, editor.savedImages()).catch(failed); render(); },
    });
    editor.setText(box.value);
    editor.setSavedImages(savedImages);
    box = host.querySelector('[data-next-message]');
    box.setAttribute('aria-label', 'First message');
    box.oninput = () => { void service.edit(box.value).catch(failed); render(); };
  }
  const open = doc.createElement('button'), action = doc.createElement('button');
  node.hidden = true; node.className = 'threads-compose';
  open.type = action.type = 'button'; open.textContent = 'New thread'; open.className = 'next-chat-new';
  note.className = 'threads-compose-note'; note.setAttribute('role', 'status');
  const unlink = doc.createElement('button');
  unlink.type = 'button'; unlink.textContent = 'Remove link';
  node.append(open, unlink, host, note, action, drafts);
  function render() {
    if (disposed) return;
    node.hidden = !ready || (!enabled && !picker && !pending && !refused.length && !note.textContent);
    unlink.hidden = !source; unlink.disabled = busy;
    host.hidden = !expanded || !enabled;
    if (!host.hidden) editFirst();
    if (editor) host.querySelector('[data-next-send]').disabled = busy || !!pending || !enabled;
    box.placeholder = source ? 'First message in a linked thread' : 'First message in a public thread';
    open.hidden = !picker && (!enabled || expanded || !!pending);
    action.hidden = !pending;
    action.textContent = pending?.state === 'failed' ? 'Retry' : 'Check status';
    action.disabled = busy || (pending?.state === 'failed' && !enabled);
    drafts.replaceChildren();
    for (const item of refused) {
      const body = doc.createElement('p'), resume = doc.createElement('button');
      body.textContent = 'Draft · ' + (item.input || 'Image');
      body.style.whiteSpace = 'pre-wrap';
      resume.type = 'button'; resume.textContent = 'Resume';
      resume.disabled = busy || !enabled || !!pending || !!box.value || !!source || !!editor?.snapshot().attachmentCount;
      resume.onclick = async () => {
        busy = true; box.readOnly = true; render();
        try {
          const saved = await service.resume(item.request_id);
          source = saved.linked_from; refused = saved.refused ?? []; expanded = true;
          editFirst(); editor.setText(saved.draft); editor.setSavedImages(saved.resumedMedia?.attachments);
          note.textContent = '';
        } catch { failed(); }
        finally { box.readOnly = false; busy = false; render(); box.focus(); }
      };
      drafts.append(body, resume);
    }
  }
  open.onclick = () => { if (picker) return onNew(); expanded = true; render(); box.focus(); };
  const failed = () => { note.textContent = 'Could not access the saved draft.'; render(); };
  async function run(explicit = false, input = box.value, media, consume) {
    if (busy || disposed || (media && (!canMedia || pending))) return false;
    if (!canMedia && pending?.state === 'failed' && (pending.attachments || pending.voice)) {
      note.textContent = 'Thread media unavailable.';
      return false;
    }
    env.clearTimeout(timer);
    const original = pending;
    let committed = false;
    busy = true; note.textContent = 'Sending'; render();
    try {
      const result = original?.state === 'sending' ? await service.check(original.request_id)
        : await service.submit(original?.input ?? input, original?.request_id, () => {
          committed = true;
          consume?.();
          if (!media?.voice && box.value === input) editor.setText('');
        }, source, media);
      pending = result.saved.pending; source = result.saved.linked_from;
      refused = result.saved.refused ?? [];
      note.textContent = result.threadId ? 'Sent' : pending?.state === 'failed' ? 'Failed' : pending ? 'Sending' : '';
      if (result.threadId) {
        expanded = !!box.value || !!editor?.snapshot().attachmentCount;
        await refresh(explicit && !expanded ? result.threadId : null);
      }
    } catch { failed(); }
    finally {
      busy = false; render();
      if (!disposed && pending?.state === 'sending' && enabled) timer = env.setTimeout(run, 5000);
    }
    return committed;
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
  return { node, setSource, canLink: () => ready && enabled && !busy && !pending && !box.value && !source && !editor?.snapshot().attachmentCount,
    dispose() { disposed = true; env.clearTimeout(timer); void editor?.dispose(); },
    enable(value, supported, chatSpawn) {
      const nextPicker = !!onNew && chatSpawn === true;
      if (picker === nextPicker && enabled === value && canMedia === supported) return;
      picker = nextPicker; enabled = value; canMedia = supported; render();
    },
    async restore() {
    try {
      const saved = await service.load();
      ready = true;
      source = saved.linked_from; box.value = saved.draft; savedImages = saved.resumedMedia?.attachments; expanded = !!box.value || !!source || !!savedImages;
      pending = saved.pending;
      refused = saved.refused ?? [];
      if (pending?.state === 'sending') void run();
      if (pending?.state === 'failed') note.textContent = 'Failed';
      render();
    } catch { failed(); }
  } };
}
module.exports = { threadOpeningView };
