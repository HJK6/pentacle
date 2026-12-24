'use strict';
const { mountChat } = require('./chat');
const { createDraftClaim, ALREADY_SENDING } = require('./draft_claim');
const { mountDeliveryRow } = require('./delivery_controls');
const { pagePictures } = require('./draft_records');
const { createThreadOpening, validThreadOpening } = require('../../pentacle-chat-core/src/services/threadRecord.ts');

// One blank composer per account, shared by every time it is opened.
const openingClaims = new Map();
function threadOpeningView({ doc, env, cc, media, namespace, store, checkScope, refresh, onNew, recorderOptions }) {
  const key = JSON.stringify(['public-opening-v2', namespace]);
  if (!openingClaims.has(namespace)) openingClaims.set(namespace, createDraftClaim());
  const claim = openingClaims.get(namespace), pictures = pagePictures(env, namespace, 'opening');
  const service = createThreadOpening({
    nextId() { const id = env.crypto.randomUUID(); carry?.(id); carry = null; return id; }, online: () => enabled && !disposed && env.navigator?.onLine !== false,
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
  let timer, disposed = false, carry = null;
  let picker = false, source, enabled = false, ready = false, busy = false, expanded = false, pending, refused = [];
  const drafts = doc.createElement('div');
  drafts.className = 'thread-recovery';
  const node = doc.createElement('div'), host = doc.createElement('div'), note = doc.createElement('span');
  const chat = mountChat(host);
  let editor, canMedia = false, box = { value: '' }, savedImages;
  function editFirst() {
    if (editor) return;
    editor = chat.compose({ host, cc: media, env, recorderOptions, streamId: 'thread:opening', drafts: new Map([['thread:opening', { text: '', version: 0, pictures }]]),
      submitText: text => run(true, text),
      submitMedia: canMedia ? (text, media, id, consume, claimed) => run(true, text, media, consume, claimed) : undefined,
      claimSubmission: claim.take, onClaimUnavailable: alreadySending,
      onImagesChanged: () => render(),
      onSavedImageRemoved() { void service.edit(box.value, editor.savedImages()).catch(failed); },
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
      const { button: resume } = mountDeliveryRow(drafts, { text: 'Draft · ' + (item.input || 'Image'), label: 'Resume',
        disabled: busy || !enabled || !!pending || !!box.value || !!source || !!editor?.snapshot().attachmentCount });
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
    }
  }
  open.onclick = () => { if (picker) return onNew(); expanded = true; render(); box.focus(); };
  const failed = () => { note.textContent = 'Could not access the saved draft.'; render(); };
  async function alreadySending() {
    note.textContent = ALREADY_SENDING; render();
    await claim.settled();
    if (note.textContent === ALREADY_SENDING) { note.textContent = ''; render(); }
  }
  async function run(explicit = false, input = box.value, media, consume, claimed) {
    if (busy || disposed || (media && (!canMedia || pending))) return false;
    if (!canMedia && pending?.state === 'failed' && (pending.attachments || pending.voice)) {
      note.textContent = 'Thread media unavailable.';
      return false;
    }
    const original = pending;
    const release = original ? () => {} : claimed || claim.take();
    if (!release) { await alreadySending(); return false; }
    env.clearTimeout(timer);
    let committed = false;
    busy = true; note.textContent = 'Sending'; render();
    if (media?.attachments) carry = consume;
    try {
      const result = original?.state === 'sending' ? await service.check(original.request_id)
        : await service.submit(original?.input ?? input, original?.request_id, saved => {
          committed = true; release();
          if (media?.voice) consume?.(); else pictures.left([saved.pending.request_id]);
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
      release(); busy = false; render();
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
    dispose() { disposed = true; env.clearTimeout(timer); chat.destroy(); },
    enable(value, supported, chatSpawn) {
      const nextPicker = !!onNew && chatSpawn === true;
      if (picker === nextPicker && enabled === value && canMedia === supported) return;
      picker = nextPicker; enabled = value; canMedia = supported; render();
    },
    async restore() {
    try {
      const saved = await service.load();
      pictures.left([saved.pending, ...(saved.refused ?? [])].map(item => item?.request_id));
      ready = true;
      source = saved.linked_from; box.value = saved.draft; savedImages = saved.resumedMedia?.attachments; expanded = !!box.value || !!source || !!savedImages || !!pictures.items.length;
      pending = saved.pending;
      refused = saved.refused ?? [];
      if (pending?.state === 'sending') void run();
      if (pending?.state === 'failed') note.textContent = 'Failed';
      render();
    } catch { failed(); }
  } };
}
module.exports = { threadOpeningView };
