'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { createThreadOutbox } = require('../renderer/next/thread_outbox');
const { createThreadActions } = require('../renderer/next/thread_actions');
const { bindThreadCapability } = require('../renderer/next/thread_capability');
const wire = require('../pentacle-chat-core/tests/fixtures/thread-wire-v1.json');

class Store {
  data = new Map();
  async transact(fn) {
    const next = new Map([...this.data].map(([key, value]) => [key, structuredClone(value)]));
    const result = await fn({ get: async key => next.get(key), put: async (key, value) => next.set(key, structuredClone(value)) });
    this.data = next; return result;
  }
}
const intent = () => ({ thread_id: wire.append_request.thread_id, request_id: wire.append_request.request_id,
  input: wire.append_request.input, expected_lead: { ...wire.append_request.expected_lead } });

test('interrupted fixture send restores without retransmission and reconciles with a fresh read ID', async () => {
  const store = new Store(); let calls = [];
  const box = createThreadOutbox({ store, scope: 'scope', clientId: 'client' });
  const draftVersion = await box.saveDraft(intent().thread_id, intent().input);
  const actions = createThreadActions({ outbox: box, nextId: () => 'fresh-read', isCurrent: () => true,
    transport: async (prefix, payload, options) => {
      calls.push({ prefix, payload, options });
      if (prefix.endsWith('.v1')) throw new Error('interrupted');
      return { type: 'thread_ledger.thread.append.status.ok', thread_id: intent().thread_id,
        request_id: 'fresh-read', original_request_id: intent().request_id, state: 'unknown' };
    } });
  await assert.rejects(actions.send({ intent: intent(), show: wire.show, fresh: true, draftVersion, confirmed: true }), /interrupted/);
  const reopened = await actions.restore(intent().thread_id);
  assert.equal(reopened.length, 1); assert.deepEqual(reopened[0].intent, intent());
  assert.equal(calls.length, 1); assert.equal(calls[0].options.requestId, intent().request_id);
  await assert.rejects(actions.send({ intent: intent(), show: wire.show, fresh: true, draftVersion, confirmed: true }), /already exists/);
  assert.equal(calls.length, 1);
  const status = await actions.reconcile(intent().thread_id, intent().request_id);
  assert.equal(status.state.state, 'pending'); assert.equal(calls.length, 2);
  assert.equal(calls[1].options.requestId, 'fresh-read'); assert.equal(calls[1].payload.original_request_id, intent().request_id);
});

test('fixture action requires explicit confirmation, fresh target and current scope', async () => {
  const store = new Store(), box = createThreadOutbox({ store, scope: 'scope', clientId: 'client' });
  const draftVersion = await box.saveDraft(intent().thread_id, intent().input);
  let calls = 0, current = true;
  const actions = createThreadActions({ outbox: box, nextId: () => 'read', isCurrent: () => current,
    transport: async () => { calls++; throw new Error('unexpected'); } });
  await assert.rejects(actions.send({ intent: intent(), show: wire.show, fresh: true }), /Explicit Send/);
  await assert.rejects(actions.send({ intent: intent(), show: wire.stale_show, fresh: true, draftVersion, confirmed: true }), /destination/);
  current = false;
  await assert.rejects(actions.send({ intent: intent(), show: wire.show, fresh: true, confirmed: true }), /scope/);
  assert.equal(calls, 0); assert.equal(await box.readIntent(intent().thread_id, intent().request_id), null);
});

test('scope change during transport suppresses the response and retains pending intent', async () => {
  const store = new Store(), box = createThreadOutbox({ store, scope: 'scope', clientId: 'client' });
  const draftVersion = await box.saveDraft(intent().thread_id, intent().input);
  let current = true;
  const actions = createThreadActions({ outbox: box, nextId: () => 'read', isCurrent: () => current,
    transport: async () => { current = false; return { ...wire.append, dispatch_id: 'dispatch' }; } });
  await assert.rejects(actions.send({ intent: intent(), show: wire.show, fresh: true, draftVersion, confirmed: true }), /scope/);
  assert.equal((await box.readStatus(intent().thread_id, intent().request_id)).state, 'pending');
});

test('capability rejects every captured change and switching away and back', () => {
  const base = { verified: true, scope: 'scope', connectionGeneration: 'connection-1', threadId: intent().thread_id,
    selectionGeneration: 'selection-1', showRevision: 'show-1', lead: { ...intent().expected_lead } };
  let current = structuredClone(base);
  const binding = bindThreadCapability({ captured: base, current: () => current });
  assert.equal(binding.isCurrent(intent()), true);
  for (const changed of [ { scope: 'other' }, { connectionGeneration: 'connection-2' }, { threadId: 'other' },
    { selectionGeneration: 'selection-2' }, { showRevision: 'show-2' }, { lead: { ...base.lead, generation: 'other' } }, { verified: false } ]) {
    current = { ...base, ...changed }; assert.equal(binding.isCurrent(intent()), false);
  }
  current = { ...base, selectionGeneration: 'selection-3' }; // back to same thread after a switch
  assert.equal(binding.isCurrent(intent()), false);
  current = structuredClone(base); assert.equal(binding.isCurrent({ ...intent(), thread_id: 'other' }), false);
  binding.invalidate(); assert.equal(binding.isCurrent(intent()), false);
});

test('stale persistence completion cannot dispatch; disposal during transport leaves recoverable intent and retired draft', async () => {
  const store = new Store(), box = createThreadOutbox({ store, scope: 'scope', clientId: 'client' });
  let current = true, releaseCommit, committed, sends = 0;
  const ready = new Promise(resolve => { committed = resolve; });
  const originalPersist = box.persistConfirmedIntent;
  box.persistConfirmedIntent = async (...args) => { const result = await originalPersist(...args); committed();
    await new Promise(resolve => { releaseCommit = resolve; }); return result; };
  const actions = createThreadActions({ outbox: box, nextId: () => 'read', isCurrent: () => current,
    transport: async () => { sends++; return wire.append; } });
  const draftVersion = await box.saveDraft(intent().thread_id, intent().input);
  const send = actions.send({ intent: intent(), show: wire.show, fresh: true, draftVersion, confirmed: true });
  await ready; current = false; releaseCommit(); await assert.rejects(send, /scope/);
  assert.equal(sends, 0); assert.equal(await box.readDraft(intent().thread_id), '');
  assert.equal((await box.listIntents(intent().thread_id))[0].state, 'pending');

  const next = createThreadOutbox({ store, scope: 'scope', clientId: 'client' });
  const second = { ...intent(), request_id: 'second' }, secondDraft = await next.saveDraft(second.thread_id, second.input);
  let releaseTransport, entered;
  const started = new Promise(resolve => { entered = resolve; });
  const other = createThreadActions({ outbox: next, nextId: () => 'another-read', isCurrent: () => true,
    transport: async () => { entered(); return await new Promise(resolve => { releaseTransport = resolve; }); } });
  const pending = other.send({ intent: second, show: wire.show, fresh: true, draftVersion: secondDraft, confirmed: true });
  await started; other.invalidate(); releaseTransport({ ...wire.append, request_id: second.request_id, dispatch_id: 'dispatch' });
  await assert.rejects(pending, /scope/);
  const reopened = createThreadOutbox({ store, scope: 'scope', clientId: 'client' });
  assert.equal(await reopened.readDraft(second.thread_id), '');
  assert.equal((await reopened.listIntents(second.thread_id)).find(item => item.intent.request_id === 'second').state, 'pending');
});

test('explicit retry follows matched not-delivered status and claims one successor', async () => {
  const store = new Store(), box = createThreadOutbox({ store, scope: 'scope', clientId: 'client' });
  const draftVersion = await box.saveDraft(intent().thread_id, intent().input);
  const calls = [];
  const actions = createThreadActions({ outbox: box, nextId: () => 'fresh-read', isCurrent: () => true,
    transport: async (prefix, payload, options) => {
      calls.push({ prefix, payload, options });
      if (prefix === 'thread_ledger.thread.append.status') return { type: 'thread_ledger.thread.append.status.ok',
        thread_id: intent().thread_id, request_id: 'fresh-read', original_request_id: intent().request_id,
        state: 'not_delivered', dispatch_id: 'first-dispatch' };
      return { type: 'thread_ledger.thread.append.v1.ok', thread_id: intent().thread_id,
        request_id: payload.request_id, state: 'admitted', dispatch_id: payload.retry_of ? 'second-dispatch' : 'first-dispatch' };
    } });
  await actions.send({ intent: intent(), show: wire.show, fresh: true, draftVersion, confirmed: true });
  const proof = await actions.reconcile(intent().thread_id, intent().request_id);
  const retry = { threadId: intent().thread_id, originalRequestId: intent().request_id, newRequestId: 'successor',
    statusRequestId: proof.statusRequestId, response: proof.response, show: wire.show, fresh: true, confirmed: true };
  await actions.retry(retry);
  assert.equal(calls.length, 3); assert.equal(calls[2].payload.retry_of, intent().request_id);
  assert.equal(calls[2].payload.input, intent().input); assert.deepEqual(calls[2].payload.expected_lead, intent().expected_lead);
  await assert.rejects(actions.retry(retry), /already exists/);
  assert.equal(calls.length, 3);
});

test('definitive stale refusal is distinct from unknown and does not block a separate new input', async () => {
  const store = new Store(), box = createThreadOutbox({ store, scope: 'refusal-scope', clientId: 'client' });
  const frames = [], first = intent(), second = { ...first, request_id: 'independent', input: 'new input' };
  const actions = createThreadActions({ outbox: box, nextId: () => 'unused', isCurrent: () => true,
    transport: async (_prefix, payload) => { frames.push(payload);
      return payload.request_id === first.request_id
        ? { type: 'thread_ledger.thread.append.v1.error', request_id: first.request_id, error_code: 'thread_public_append_stale_lead' }
        : { type: 'thread_ledger.thread.append.v1.ok', thread_id: second.thread_id, request_id: second.request_id,
          state: 'admitted', dispatch_id: 'new-dispatch' };
    } });
  const firstDraft = await box.saveDraft(first.thread_id, first.input);
  assert.equal((await actions.send({ intent: first, show: wire.show, fresh: true, draftVersion: firstDraft, confirmed: true })).state, 'refused_stale_lead');
  const secondDraft = await box.saveDraft(second.thread_id, second.input);
  assert.equal((await actions.send({ intent: second, show: wire.show, fresh: true, draftVersion: secondDraft, confirmed: true })).state, 'admitted');
  assert.deepEqual(frames.map(frame => frame.request_id), [first.request_id, second.request_id]);
});
