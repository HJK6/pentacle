'use strict';

const { decodeThreadShow } = require('../../pentacle-chat-core/src/services/threadTimeline.ts');
const present = value => typeof value === 'string' && !!value.trim();
const same = (a, b) => present(a?.stream_id) && present(a.generation)
  && a.stream_id === b?.stream_id && a.generation === b?.generation;

// Only the service can attest every hop since the saved registration.
// A prior receipt may predate several uninterrupted native resumes.
function resumes(id, prior, chat, proof) {
  if (!proof || typeof proof !== 'object' || Array.isArray(proof)) return false;
  const multiple = Object.hasOwn(proof, 'earlier_generations');
  if (Object.keys(proof).length !== (multiple ? 5 : 4)
    || !['thread_id', 'stream_id', 'previous_generation', 'generation'].every(key =>
      Object.hasOwn(proof, key) && present(proof[key]))
    || proof.thread_id !== id || !same(chat, proof) || prior.stream_id !== chat.stream_id) return false;
  const earlier = multiple ? proof.earlier_generations : [];
  if (!Array.isArray(earlier) || (multiple && !earlier.length)) return false;
  const history = [...earlier, proof.previous_generation];
  return history.every(present) && history.includes(prior.generation)
    && new Set([...history, proof.generation]).size === history.length + 1;
}

// The Chat form holds the key during a submit. Keep the same choice across
// lost connections, when the form and its socket have both been destroyed.
function createThreadChat({ namespace, store, cc }) {
  const bindingKey = id => JSON.stringify(['thread-chat', namespace, id]);
  async function start(choice) {
    const fields = { host: choice.hostId, provider: choice.provider, model: choice.model, effort: choice.effort,
      catalog_version: choice.catalogVersion, resolution_source: choice.resolutionSource,
      ...(choice.account ? { account: choice.account } : {}) };
    const key = JSON.stringify(['thread-spawn', namespace, fields]);
    const requestId = await store.transact(async tx => {
      const pending = await tx.get(key);
      if (pending) return pending;
      await tx.put(key, choice.idempotencyKey);
      return choice.idempotencyKey;
    });
    const type = 'thread_ledger.thread.spawn';
    const reply = await cc.threadSpawn(namespace, { type, request_id: requestId, ...fields });
    if (reply?.type !== type + '.ok' || reply.request_id !== requestId || !present(reply.thread_id)
      || !present(reply.chat?.stream_id) || !present(reply.chat.generation)) throw new Error('Thread start unconfirmed');
    await store.transact(async tx => {
      const prior = await tx.get(bindingKey(reply.thread_id));
      if (prior && !same(prior, reply.chat)) throw new Error('Thread binding changed');
      await tx.put(bindingKey(reply.thread_id), reply.chat);
    });
    return { id: reply.thread_id, async complete() {
      await store.transact(async tx => { if (await tx.get(key) === requestId) await tx.put(key, null); });
    } };
  }

  // A receipt can constrain a fresh show, never grant access by itself.
  // Keep the native receipt even when a different lead accepts ledger replies.
  async function resolve(id, reply, currentShow) {
    const show = decodeThreadShow(reply, id);
    return store.transact(async tx => {
      const prior = await tx.get(bindingKey(id));
      if (!show) return { native: !!prior || !!reply?.chat, chat: null };
      if (!Object.hasOwn(show, 'chat')) {
        const native = !!prior && show.state === 'open';
        const lead = show.lead;
        const route = (show.append_protocol === 'composite_v1' && same(lead, show.append_target))
          || (show.append_protocol === 'composite_v2' && show.append_target === null);
        if (native && route && show.canonical_thread_id === id && show.merged_into === null
          && show.lead_qualifies === true && present(lead?.stream_id) && present(lead.generation)
          && present(prior.stream_id) && present(prior.generation)
          && prior.stream_id !== lead.stream_id && prior.generation !== lead.generation)
          return { native: false, chat: null, change: { prior, lead } };
        return { native, chat: null };
      }
      const valid = show.state === 'open' && show.canonical_thread_id === id && show.merged_into === null
        && show.lead_qualifies === true && same(show.chat, show.lead);
      if (valid && prior && !same(show.chat, prior)) {
        if (!resumes(id, prior, show.chat, show.chat_resume) || currentShow?.() !== true)
          return { native: true, chat: null };
        await tx.put(bindingKey(id), show.chat);
        // Throw inside the transaction to abort the write on a late disconnect.
        if (currentShow() !== true) throw new Error('Thread binding changed');
      }
      // A thread created on another device has no local start receipt. Keep
      // its verified binding so loss of show.chat cannot enable scoped sends.
      if (valid && !prior) await tx.put(bindingKey(id), show.chat);
      return { native: true, chat: valid ? show.chat : null };
    });
  }
  return { start, resolve };
}
// A native row keeps its original authorized registration across a retry or
// connection change. Re-read through the scoped bridge immediately before a
// write. A fresh socket may have the same account but a different epoch.
function registeredSendGuard({ cc, namespace, threadId, streamId, generation }) {
  const expected = { stream_id: streamId, generation };
  const unavailable = () => new Error('Couldn’t verify the thread’s agent. Your draft is saved.');
  const changed = () => new Error('The thread’s agent changed.');
  const verify = async () => {
    if (!namespace || !present(threadId) || !present(streamId) || !present(generation)) throw unavailable();
    let scope, result, current;
    try {
      scope = await cc.threadScopeGet();
      if (scope?.namespace !== namespace) throw unavailable();
      result = await cc.threadShow(namespace, threadId, 'composite_v2', 'refresh');
      current = await cc.threadScopeGet();
    } catch (_) { throw unavailable(); }
    if (current?.namespace !== namespace || current.connectionGeneration !== scope.connectionGeneration) throw unavailable();
    const show = decodeThreadShow(result, threadId);
    if (!show) throw unavailable();
    if (show.state !== 'open' || show.canonical_thread_id !== threadId || show.merged_into !== null
      || show.lead_qualifies !== true || !same(show.chat, expected) || !same(show.lead, expected)) throw changed();
  };
  return Object.assign(verify, { registration: { threadId, streamId, generation } });
}
module.exports = { createThreadChat, registeredSendGuard };
