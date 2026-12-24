'use strict';

const { test } = require('node:test');
const assert = require('node:assert/strict');
const { JSDOM } = require('jsdom');
const {
  mountComposer,
  VOICE_SAMPLE_MS,
  VOICE_VISIBLE_BARS,
  VOICE_BUBBLE_BARS,
} = require('../renderer/next/composer');
const { createAccountDrafts } = require('../renderer/next/draft_records');

const flush = () => new Promise(resolve => setImmediate(resolve));

function fixture(t, { streamId = 'fixture:chat', upload, sessions, registered, replyTarget, drafts = new Map() } = {}) {
  const dom = new JSDOM('<!doctype html><body><div id="host"></div><div id="thread"></div></body>', { pretendToBeVisual: true });
  const document = dom.window.document;
  const timers = new Map();
  const calls = [];
  const urls = [];
  const urlApi = {
    createObjectURL() { const url = `blob:fixture-${urls.length + 1}`; urls.push(url); return url; },
    revokeObjectURL() {},
  };
  let now = 0;
  let level = 0;
  let durationMs = 0;
  let timerId = 0;
  let takeId = 0;
  const env = {
    isSecureContext: true,
    navigator: { mediaDevices: { getUserMedia: async () => ({}) } },
    performance: { now: () => now },
    crypto: { randomUUID: () => `fixture-take-${++takeId}` },
    FileReader: dom.window.FileReader,
    Image: dom.window.Image,
    URL: urlApi,
    PentacleChatCore: { MAX_CHAT_ATTACHMENTS: 5 },
    setInterval(fn, ms) { const id = ++timerId; timers.set(id, { fn, ms }); return id; },
    clearInterval(id) { timers.delete(id); },
  };
  const chatStore = {
    getState: () => ({ sessions: sessions || [{ stream_id: streamId, session_kind: 'agent' }] }),
    sendTurn(...args) { calls.push({ type: 'sendTurn', args }); return `optimistic-${calls.length}`; },
  };
  const cc = {
    async chatUploadBlob(payload) {
      calls.push({ type: 'chatUploadBlob', payload });
      return upload ? upload(payload) : { ok: true, blob_sha: 'a'.repeat(64) };
    },
    async chatTranscribeBlob(payload) {
      calls.push({ type: 'chatTranscribeBlob', payload });
      return { ok: true, text: 'recognized words' };
    },
  };
  const recorder = {
    interrupted: null,
    async start() { calls.push({ type: 'recorder.start' }); },
    poll() { calls.push({ type: 'recorder.poll' }); return { level, durationMs }; },
    async stop() {
      calls.push({ type: 'recorder.stop' });
      return { blob: new Blob(['synthetic audio'], { type: 'audio/wav' }), durationS: durationMs / 1000 };
    },
    async discard() { calls.push({ type: 'recorder.discard' }); },
    setInterruptionHandler(handler) { this.interrupted = handler; },
  };
  const controller = mountComposer({
    host: document.querySelector('#host'), transcript: document.querySelector('#thread'),
    streamId, drafts, cc, chatStore, env, recorder, registered, replyTarget,
  });
  t.after(async () => { await controller.dispose(); dom.window.close(); });
  return {
    dom, document, env, timers, calls, drafts, urls, controller, cc, chatStore, recorder,
    setSample(nextLevel, elapsedMs) { level = nextLevel; durationMs = elapsedMs; now = elapsedMs; },
    tick() { for (const timer of [...timers.values()]) timer.fn(); },
    get input() { return document.querySelector('[data-next-message]'); },
    get mic() { return document.querySelector('[data-next-mic]'); },
    get send() { return document.querySelector('[data-next-send]'); },
    get panel() { return document.querySelector('[data-next-voice-panel]'); },
    get thread() { return document.querySelector('#thread'); },
  };
}

async function startRecording(u) {
  u.mic.click();
  await flush();
  await flush();
}

async function waitFor(predicate, description) {
  for (let index = 0; index < 50; index++) {
    if (predicate()) return;
    await flush();
  }
  assert.fail(`Timed out waiting for ${description}`);
}

test('U3: mic and send swap with text, Enter sends, and Shift+Enter keeps the line break path', async t => {
  const u = fixture(t);
  assert.equal(u.mic.hidden, false);
  assert.equal(u.send.hidden, true);
  assert.ok(u.mic.querySelector('svg rect'), 'microphone control uses a microphone glyph');
  assert.equal(u.send.querySelector('svg path')?.getAttribute('d'), 'M12 19V5M6 11l6-6 6 6');

  u.input.value = 'hello';
  u.input.dispatchEvent(new u.dom.window.Event('input', { bubbles: true }));
  assert.equal(u.mic.hidden, true);
  assert.equal(u.send.hidden, false);

  const shifted = new u.dom.window.KeyboardEvent('keydown', { key: 'Enter', shiftKey: true, bubbles: true, cancelable: true });
  u.input.dispatchEvent(shifted);
  assert.equal(shifted.defaultPrevented, false);
  assert.equal(u.calls.filter(call => call.type === 'sendTurn').length, 0);

  const entered = new u.dom.window.KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true });
  u.input.dispatchEvent(entered);
  assert.equal(entered.defaultPrevented, true);
  await waitFor(() => u.calls.some(call => call.type === 'sendTurn'), 'the shared store send');
  assert.equal(u.calls.find(call => call.type === 'sendTurn').args[1], 'hello');
  assert.equal(u.input.value, '');
  assert.equal(u.mic.hidden, false);
  assert.equal(u.send.hidden, true);
});

test('U3: textarea growth stops at 160 px and scrolls after the cap', t => {
  const u = fixture(t);
  let measured = 240;
  Object.defineProperty(u.input, 'scrollHeight', { configurable: true, get: () => measured });
  u.input.value = 'a long message';
  u.input.dispatchEvent(new u.dom.window.Event('input', { bubbles: true }));
  assert.equal(u.input.style.height, '160px');
  assert.equal(u.input.style.overflowY, 'auto');

  measured = 40;
  u.input.dispatchEvent(new u.dom.window.Event('input', { bubbles: true }));
  assert.equal(u.input.style.height, '40px');
  assert.equal(u.input.style.overflowY, 'hidden');
});

test('a new placeholder fits the empty box and leaves a draft or a covered box at its height', t => {
  const u = fixture(t);
  let measured = 44;
  Object.defineProperty(u.input, 'scrollHeight', { configurable: true, get: () => measured });
  u.controller.setPlaceholder('Message a thread with a long name');
  assert.equal(u.input.placeholder, 'Message a thread with a long name');
  assert.equal(u.input.style.height, '44px');
  measured = 0;
  u.controller.setPlaceholder('Message a covered box');
  assert.equal(u.input.placeholder, 'Message a covered box');
  assert.equal(u.input.style.height, '44px', 'a box without a layout keeps its height');
  measured = 22;
  u.input.value = 'Draft';
  u.controller.setPlaceholder('Message another name');
  assert.equal(u.input.placeholder, 'Message another name');
  assert.equal(u.input.style.height, '44px');
});

test('U3: drafts are keyed by chat stream and survive composer disposal', async t => {
  const u = fixture(t);
  u.input.value = 'chat A draft';
  u.input.dispatchEvent(new u.dom.window.Event('input', { bubbles: true }));
  await u.controller.dispose();

  const host = u.document.querySelector('#host');
  const reopened = mountComposer({
    host, transcript: u.thread, streamId: 'fixture:chat', drafts: u.drafts,
    cc: u.cc, chatStore: u.chatStore, env: u.env, recorder: u.recorder,
  });
  assert.equal(host.querySelector('[data-next-message]').value, 'chat A draft');
  await reopened.dispose();

  const other = mountComposer({
    host, transcript: u.thread, streamId: 'fixture:other', drafts: u.drafts,
    cc: u.cc, chatStore: u.chatStore, env: u.env, recorder: u.recorder,
  });
  assert.equal(host.querySelector('[data-next-message]').value, '');
  await other.dispose();
});

test('Target State 6: picker keeps the current JPEG/PNG contract and sends through the bridge and shared store', async t => {
  const u = fixture(t);
  const fileInput = u.document.querySelector('[data-next-file-input]');
  assert.equal(fileInput.accept, 'image/jpeg,image/png');
  assert.equal(fileInput.multiple, true);

  u.env.Image = class FakeImage {
    naturalWidth = 16;
    naturalHeight = 12;
    set src(_value) { queueMicrotask(() => this.onload()); }
  };
  const image = new u.dom.window.File([new Uint8Array([1, 2, 3, 4])], 'fixture.png', { type: 'image/png' });
  Object.defineProperty(fileInput, 'files', { configurable: true, value: [image] });
  fileInput.dispatchEvent(new u.dom.window.Event('change', { bubbles: true }));
  await waitFor(() => u.document.querySelector('[data-attachment-id]'), 'the image draft chip');
  assert.equal(u.send.hidden, false);

  u.send.click();
  assert.equal(u.document.querySelector('[data-next-upload]')?.textContent, 'Uploading');
  await waitFor(() => u.calls.some(call => call.type === 'sendTurn'), 'the shared store attachment send');
  assert.equal(u.document.querySelector('[data-next-upload]').hidden, true);
  const upload = u.calls.find(call => call.type === 'chatUploadBlob');
  assert.equal(upload.payload.sizeHintBytes, image.size);
  const sent = u.calls.find(call => call.type === 'sendTurn').args;
  assert.equal(sent[1], '');
  assert.equal(sent[2][0].mime, 'image/png');
  assert.equal(sent[2][0].key, 'a'.repeat(64));
});

test('clipboard images use the ordinary attachment path without cancelling native text paste', async t => {
  const u = fixture(t);
  u.env.Image = class FakeImage {
    naturalWidth = 16;
    naturalHeight = 12;
    set src(_value) { queueMicrotask(() => this.onload()); }
  };
  const image = new u.dom.window.File([new Uint8Array([1, 2, 3, 4])], 'clipboard.png', { type: 'image/png' });
  const paste = clipboardData => {
    const event = new u.dom.window.Event('paste', { bubbles: true, cancelable: true });
    Object.defineProperty(event, 'clipboardData', { value: clipboardData });
    u.input.dispatchEvent(event);
    assert.equal(event.defaultPrevented, false);
  };

  paste({ items: [{ kind: 'string', type: 'text/plain' }], files: [] });
  assert.equal(u.send.hidden, true);
  paste({ items: [{ kind: 'file', type: image.type, getAsFile: () => image }], files: [image] });
  const chips = () => u.document.querySelectorAll('.next-composer-attachment');
  await waitFor(() => chips().length === 1, 'the pasted image draft chip');
  u.send.click();
  await waitFor(() => u.calls.some(call => call.type === 'sendTurn'), 'the pasted image send');
  assert.equal(u.calls.filter(call => call.type === 'chatUploadBlob').length, 1);
  assert.equal(u.calls.find(call => call.type === 'sendTurn').args[2][0].name, 'clipboard.png');
  await waitFor(() => chips().length === 0, 'the sent draft to clear');

  paste({ items: [{ kind: 'file', type: image.type, getAsFile: () => null }], files: [image] });
  await waitFor(() => chips().length === 1, 'the clipboard FileList fallback');
});

test('Target State 6: attachment validation rejects unsupported, empty, oversized and undecodable images', async t => {
  const u = fixture(t);
  const fileInput = u.document.querySelector('[data-next-file-input]');
  const select = async file => {
    Object.defineProperty(fileInput, 'files', { configurable: true, value: [file] });
    fileInput.dispatchEvent(new u.dom.window.Event('change', { bubbles: true }));
    await flush();
    await flush();
  };

  await select({ type: 'application/pdf', size: 10, name: 'report.pdf' });
  assert.match(u.document.querySelector('.next-composer-error').textContent, /Only JPEG and PNG/);
  await select({ type: 'image/png', size: 0, name: 'empty.png' });
  assert.match(u.document.querySelector('.next-composer-error').textContent, /Empty images/);
  await select({ type: 'image/png', size: 25 * 1024 * 1024 + 1, name: 'large.png' });
  assert.match(u.document.querySelector('.next-composer-error').textContent, /25 MiB/);

  u.env.Image = class InvalidImage {
    set src(_value) { queueMicrotask(() => this.onerror()); }
  };
  await select(new u.dom.window.File([new Uint8Array([1, 2, 3])], 'bad.png', { type: 'image/png' }));
  assert.match(u.document.querySelector('.next-composer-error').textContent, /could not be decoded/);
  assert.equal(u.document.querySelector('[data-attachment-id]'), null);
  assert.equal(u.calls.some(call => call.type === 'chatUploadBlob'), false);
});

test('U4: recorder samples once per 70 ms, shows the newest 110 bars, fades older bars and updates the clock', async t => {
  const u = fixture(t);
  await startRecording(u);
  assert.deepEqual([...u.timers.values()].map(timer => timer.ms), [VOICE_SAMPLE_MS]);
  assert.equal(VOICE_SAMPLE_MS, 70);

  for (let index = 0; index < 120; index++) {
    u.setSample(index / 119, (index + 1) * VOICE_SAMPLE_MS);
    u.tick();
  }
  let bars = [...u.panel.querySelectorAll('[data-next-voice-bar]')];
  assert.equal(bars.length, VOICE_VISIBLE_BARS);
  assert.equal(bars[0].dataset.sample, '10');
  assert.equal(bars.at(-1).dataset.sample, '119');
  assert.ok(Number(bars[0].style.opacity) < Number(bars.at(-1).style.opacity));

  u.setSample(0.7, 61_000);
  u.tick();
  assert.equal(u.panel.querySelector('[data-next-voice-time]').textContent, '1:01');
  bars = [...u.panel.querySelectorAll('[data-next-voice-bar]')];
  assert.equal(bars.length, VOICE_VISIBLE_BARS);
});

test('U4: sent take shows a Sending bubble with 22 reduced bars and its duration before transcript send', async t => {
  let releaseUpload;
  const uploadGate = new Promise(resolve => { releaseUpload = resolve; });
  const u = fixture(t, { upload: () => uploadGate });
  await startRecording(u);
  for (let index = 0; index < 44; index++) {
    u.setSample(index % 2 ? 1 : 0.1, (index + 1) * VOICE_SAMPLE_MS);
    u.tick();
  }
  u.panel.querySelector('[data-next-voice-send]').click();
  await waitFor(() => u.thread.querySelector('[data-next-voice-pending]'), 'the pending voice bubble');
  const pending = u.thread.querySelector('[data-next-voice-pending]');
  assert.equal(pending.querySelector('[data-next-voice-status]').textContent, 'Sending');
  assert.equal(pending.querySelectorAll('[data-next-voice-bar]').length, VOICE_BUBBLE_BARS);
  assert.equal(pending.querySelector('[data-next-voice-duration]').textContent, '0:03');
  assert.equal(VOICE_BUBBLE_BARS, 22);
  assert.equal(u.calls.some(call => call.type === 'sendTurn'), false);

  releaseUpload({ ok: true, blob_sha: 'b'.repeat(64) });
  await waitFor(() => u.calls.some(call => call.type === 'sendTurn'), 'the transcribed shared-store send');
  assert.equal(u.calls.find(call => call.type === 'sendTurn').args[1], 'recognized words');
  assert.equal(u.calls.find(call => call.type === 'sendTurn').args[3].meta.voice.duration_s, 3.08);
  assert.equal(u.thread.querySelector('[data-next-voice-pending]'), null);
});

for (const [name, action] of [
  ['pane switch', u => u.controller.cancelRecording()],
  ['terminal toggle', u => u.controller.cancelRecording()],
  ['close', u => u.controller.dispose()],
]) {
  test(`U4: ${name} discards the active capture without upload or send`, async t => {
    const u = fixture(t);
    await startRecording(u);
    assert.equal(u.timers.size, 1);
    await action(u);
    await flush();
    assert.equal(u.calls.filter(call => call.type === 'recorder.discard').length, 1);
    assert.equal(u.calls.some(call => call.type === 'chatUploadBlob'), false);
    assert.equal(u.calls.some(call => call.type === 'sendTurn'), false);
    assert.equal(u.timers.size, 0);
  });
}

test('U4: recording cancel button discards the take', async t => {
  const u = fixture(t);
  await startRecording(u);
  u.panel.querySelector('[data-next-voice-cancel]').click();
  await flush();
  assert.equal(u.calls.filter(call => call.type === 'recorder.discard').length, 1);
  assert.equal(u.calls.some(call => call.type === 'chatUploadBlob'), false);
  assert.equal(u.panel.hidden, true);
  assert.equal(u.timers.size, 0);
});

test('fluid voice: recording in another pane discards the first take and starts only after its microphone is released', async t => {
  const first = fixture(t, { streamId: 'fixture:first' });
  const second = fixture(t, { streamId: 'fixture:second' });
  let release;
  const originalDiscard = first.recorder.discard;
  first.recorder.discard = () => new Promise(resolve => { release = resolve; });
  await startRecording(first);
  assert.equal(first.controller.snapshot().voicePhase, 'recording');
  second.mic.click();
  await flush();
  first.recorder.discard = originalDiscard;
  if (release) release();
  await flush();
  assert.equal(first.controller.snapshot().voicePhase, 'idle', 'the other pane actually stopped');
  assert.equal(second.controller.snapshot().voicePhase, 'recording');
  assert.equal(first.calls.some(c => c.type === 'sendTurn'), false);
  await second.controller.cancelRecording();
});

test('fluid voice: a pending permission request is retired before the next pane acquires', async t => {
  const first = fixture(t, { streamId: 'fixture:pending' });
  const second = fixture(t, { streamId: 'fixture:next' });
  let finishStart;
  first.recorder.start = () => new Promise(resolve => { finishStart = resolve; });
  first.mic.click();
  assert.equal(first.controller.snapshot().voicePhase, 'starting');
  second.mic.click();
  await flush();
  assert.equal(second.calls.some(c => c.type === 'recorder.start'), false);
  finishStart();
  await flush();
  assert.equal(first.controller.snapshot().voicePhase, 'idle');
  assert.equal(second.controller.snapshot().voicePhase, 'recording');
  await second.controller.cancelRecording();
});

test('a session generation change while submission is pending cannot redirect the message', async t => {
  const sessions = [{ stream_id:'fixture:chat', session_kind:'session', session_generation:'first' }];
  const u = fixture(t, {sessions});
  u.input.value = 'keep here';
  u.input.dispatchEvent(new u.dom.window.Event('input'));
  u.send.click();
  sessions[0].session_generation = 'second';
  await flush();
  assert.equal(u.calls.filter(row => row.type === 'sendTurn').length, 0);
  assert.equal(u.input.value, 'keep here');
});

for (const committed of [false, true]) test(`ordinary Chat discards a failed voice take when leaving (${committed ? 'server mandate' : 'client upload'})`, async t => {
  const u = fixture(t, { upload: async () => ({ ok: false }), sessions: [{ stream_id: 'fixture:chat', session_kind: 'ordinary', session_generation: 'fixture-generation' }] });
  if (committed) {
    u.env.crypto.randomUUID = () => 'aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee';
    u.cc.chatOutboundCommit = async () => { u.calls.push({ type: 'committed-voice' }); return { ok: true, server_send: true }; };
    u.cc.chatOutboundCancel = async () => { u.calls.push({ type: 'cancel-voice' }); return { ok: true }; };
  }
  await startRecording(u); u.setSample(.5, 2000);
  u.document.querySelector('[data-next-voice-send]').click();
  await waitFor(() => u.thread.querySelector('[data-next-voice-retry]'), 'failed recording Retry');
  assert.equal(u.thread.querySelector('[data-next-voice-status]').textContent, 'Failed to send');
  await u.controller.dispose(); await flush();
  if (committed) assert.ok(u.calls.some(call => call.type === 'cancel-voice'));
  const returned = mountComposer({ host: u.document.querySelector('#host'), transcript: u.thread,
    streamId: 'fixture:chat', drafts: u.drafts, cc: u.cc, chatStore: u.chatStore, env: u.env, recorder: u.recorder });
  t.after(() => returned.dispose());
  assert.equal(u.thread.querySelector('[data-next-voice-pending]'), null);
  assert.equal(returned.snapshot().voicePhase, 'idle');
  assert.equal(u.calls.filter(call => call.type === 'sendTurn').length, 0);
});


test('a voice reply discarded while it waits for the connection is never sent', async t => {
  let back;
  const reply = { messageId: 'line', connected: () => true, verify: () => new Promise(resolve => { back = resolve; }) };
  const u = fixture(t, { replyTarget: () => reply });
  await startRecording(u);
  u.setSample(0.5, 1000);
  u.document.querySelector('[data-next-voice-send]').click();
  await waitFor(() => back, 'the wait');
  await u.controller.cancelRecording();
  back(); await flush(); await flush();
  assert.equal(u.calls.filter(call => ['chatUploadBlob', 'sendTurn'].includes(call.type)).length, 0);
  assert.equal(u.thread.querySelector('[data-next-voice-pending]'), null);
});

test('registered draft refusal keeps the input and sends no ordinary turn', async t => {
  const u = fixture(t, { registered: { verify: async () => { throw new Error('The thread’s agent changed.'); } } });
  u.input.value = 'stay in this thread'; u.input.dispatchEvent(new u.dom.window.Event('input')); u.send.click();
  await flush(); await flush();
  assert.equal(u.calls.filter(row => row.type === 'sendTurn').length, 0);
  assert.equal(u.input.value, 'stay in this thread');
  assert.match(u.document.querySelector('[role="alert"]').textContent, /thread’s agent changed/);
});

test('one registered draft claim survives Back and reopen until admission, without clearing a new edit', async t => {
  let confirm;
  const registered = { verify: () => new Promise(resolve => { confirm = resolve; }) };
  const u = fixture(t, { registered });
  u.input.value = 'original'; u.input.dispatchEvent(new u.dom.window.Event('input')); u.send.click();
  await flush(); assert.ok(confirm);
  await u.controller.dispose();
  const second = mountComposer({ host: u.document.querySelector('#host'), transcript: u.thread, streamId: 'fixture:chat',
    drafts: u.drafts, cc: u.cc, chatStore: u.chatStore, env: u.env, recorder: u.recorder, registered });
  t.after(() => second.dispose());
  u.send.click(); await flush();
  assert.equal(u.calls.filter(row => row.type === 'sendTurn').length, 0);
  confirm(); await flush(); await flush();
  const admitted = u.calls.filter(row => row.type === 'sendTurn'); assert.equal(admitted.length, 1);
  u.input.value = 'newer'; u.input.dispatchEvent(new u.dom.window.Event('input'));
  admitted[0].args[3].registered.onAdmitted();
  assert.equal(u.input.value, 'newer');
  assert.equal(u.drafts.get('fixture:chat').text, 'newer');
});

async function heldPhoto(t) {
  let finish;
  const u = fixture(t, { upload: () => new Promise(resolve => { finish = () => resolve({ ok: true, blob_sha: 'a'.repeat(64) }); }) });
  u.env.Image = class { naturalWidth = 12; naturalHeight = 10; set src(_) { queueMicrotask(() => this.onload()); } };
  const picker = u.document.querySelector('[data-next-file-input]');
  Object.defineProperty(picker, 'files', { configurable: true, value: [new u.dom.window.File(['test'], 'picture.png', { type: 'image/png' })] });
  picker.dispatchEvent(new u.dom.window.Event('change'));
  await waitFor(() => u.document.querySelector('[data-attachment-id]'), 'selected photo');
  const type = text => { u.input.value = text; u.input.dispatchEvent(new u.dom.window.Event('input')); };
  type('with a photo'); u.send.click();
  await waitFor(() => finish, 'held upload');
  await u.controller.dispose();
  const reopened = mountComposer({ host: u.document.querySelector('#host'), transcript: u.thread, streamId: 'fixture:chat',
    drafts: u.drafts, cc: u.cc, chatStore: u.chatStore, env: u.env, recorder: u.recorder });
  t.after(() => reopened.dispose());
  assert.equal(u.input.value, 'with a photo', 'the words stay until the message is accepted');
  return { ...u, get input() { return u.input; }, get send() { return u.send; }, type, finish: () => finish(),
    sent: () => u.calls.filter(row => row.type === 'sendTurn'), photos: () => u.document.querySelectorAll('.next-composer-attachment').length };
}

test('an ordinary Chat draft sends once when Send is pressed again after Back and reopen', async t => {
  const u = await heldPhoto(t);
  u.send.click(); await flush();
  const notice = u.document.querySelector('[role="alert"]').textContent;
  u.finish(); await waitFor(() => u.sent().length, 'admission');
  await flush(); await flush();
  assert.equal(u.sent().length, 1);
  assert.deepEqual(u.sent()[0].args.slice(0, 2), ['fixture:chat', 'with a photo']);
  assert.equal(u.calls.filter(row => row.type === 'chatUploadBlob').length, 1, 'the second press starts no second upload');
  assert.equal(notice, 'A message is already sending. Please wait.');
  assert.equal(u.input.value, ''); assert.equal(u.photos(), 0);
  assert.equal(u.document.querySelector('[role="alert"]').hidden, true, 'the notice ends with the send');
});

test('a newer ordinary Chat edit after Back stays while the first message takes only its own photo', async t => {
  const u = await heldPhoto(t);
  u.type('newer words'); u.finish();
  await waitFor(() => u.sent().length, 'admission'); await flush();
  assert.equal(u.input.value, 'newer words'); assert.equal(u.drafts.get('fixture:chat').text, 'newer words');
  assert.equal(u.photos(), 0, 'the reopened box no longer shows the sent photo');
});

test('a stored voice take keeps the registration of its own thread message', async t => {
  const { registeredSendGuard } = require('../renderer/next/thread_chat');
  const { registration } = registeredSendGuard({ cc: {}, namespace: 'n', threadId: 'thr-one', streamId: 'fixture:chat', generation: 'first' });
  const u = fixture(t, { registered: { verify: Object.assign(async () => {}, { registration }) },
    sessions: [{ stream_id: 'fixture:chat', session_kind: 'agent', session_generation: 'first' }] });
  u.env.crypto.randomUUID = () => '0d5e8c52-6a0e-4f0e-9a43-2b1f5d0c7e11';
  u.cc.chatOutboundGet = async () => ({ ok: true, state: 'committed' });
  await startRecording(u);
  u.setSample(0.5, 3000); u.tick();
  const committed = new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error('Timed out waiting for the voice commit')), 10000);
    t.after(() => clearTimeout(timer));
    u.cc.chatOutboundCommit = async unit => {
      clearTimeout(timer);
      resolve(unit);
      return { ok: true, server_send: true };
    };
  });
  u.panel.querySelector('[data-next-voice-send]').click();
  const unit = await committed;
  assert.deepEqual(unit.send_mandate.expected_chat, { thread_id: 'thr-one', generation: 'first' });
});

test('a refusal after admission says why and does not release a newer send', async t => {
  let verified = 0, hold;
  const u = fixture(t, { registered: { verify: async () => { if (++verified === 2) await new Promise(resolve => { hold = resolve; }); } } });
  const write = text => { u.input.value = text; u.input.dispatchEvent(new u.dom.window.Event('input', { bubbles: true })); u.send.click(); };
  const turns = () => u.calls.filter(call => call.type === 'sendTurn');
  write('first'); await waitFor(() => turns().length === 1, 'the first send');
  const { registered } = turns()[0].args[3];
  registered.onAdmitted();
  write('second'); await waitFor(() => hold, 'the second verification');
  registered.onRefused(new Error('The thread’s agent changed.'));
  assert.match(u.document.querySelector('#host').textContent, /The thread’s agent changed\./);
  u.send.click(); await flush(); await flush();
  assert.equal(verified, 2, 'the second send is still the only one under way');
  hold(); await waitFor(() => turns().length === 2, 'the second send');
  assert.equal(turns()[1].args[1], 'second');
});

// Each picture is read when the test says so.
function heldReads(u) {
  const reads = [];
  u.env.Image = class { naturalWidth = 12; naturalHeight = 10; set src(_) { reads.push(() => this.onload()); } };
  return {
    pick(name) {
      const event = new u.dom.window.Event('paste');
      const file = new u.dom.window.File([name], name, { type: 'image/png' });
      Object.defineProperty(event, 'clipboardData', { value: { items: [{ kind: 'file', type: file.type, getAsFile: () => file }], files: [file] } });
      u.input.dispatchEvent(event);
    },
    // The first or the second that is still being read.
    async finish(index = 0) {
      await waitFor(() => reads[index], 'a picture to read');
      reads.splice(index, 1)[0]();
      for (let i = 0; i < 20; i++) await flush();
    },
    names: () => [...u.document.querySelectorAll('.next-composer-attachment-name')].map(node => node.textContent),
  };
}

test('two pictures pasted one after the other both arrive, in the order they were pasted', async t => {
  const u = fixture(t), pictures = heldReads(u);
  pictures.pick('one.png'); pictures.pick('two.png');
  await pictures.finish(1); await pictures.finish();
  assert.deepEqual(pictures.names(), ['one.png', 'two.png']);
  u.send.click();
  await waitFor(() => u.calls.some(call => call.type === 'sendTurn'), 'the message');
  assert.deepEqual(u.calls.find(call => call.type === 'sendTurn').args[2].map(item => item.name), ['one.png', 'two.png']);
});

test('a picture still being read when the chat is left is in that chat again, and in no other', async t => {
  const u = fixture(t), pictures = heldReads(u);
  const open = streamId => mountComposer({ host: u.document.querySelector('#host'), transcript: u.thread, streamId,
    drafts: u.drafts, cc: u.cc, chatStore: u.chatStore, env: u.env, recorder: u.recorder });
  pictures.pick('one.png'); await flush(); await u.controller.dispose();
  const other = open('fixture:other'); t.after(() => other.dispose());
  await pictures.finish();
  assert.deepEqual(pictures.names(), []);
  await other.dispose();
  const back = open('fixture:chat'); t.after(() => back.dispose());
  assert.deepEqual(pictures.names(), ['one.png']);
});

test('a picture pasted while a message uploads goes with the next one, without the sent words', async t => {
  let finish;
  const u = fixture(t, { upload: () => finish ? { ok: true, blob_sha: 'b'.repeat(64) }
    : new Promise(resolve => { finish = () => resolve({ ok: true, blob_sha: 'a'.repeat(64) }); }) }), pictures = heldReads(u);
  u.input.value = 'first words'; u.input.dispatchEvent(new u.dom.window.Event('input'));
  pictures.pick('one.png'); await pictures.finish();
  u.send.click(); await waitFor(() => finish, 'the held upload');
  pictures.pick('two.png'); await pictures.finish(); finish();
  const sent = () => u.calls.filter(call => call.type === 'sendTurn').map(call => [call.args[1], ...call.args[2].map(item => item.name)]);
  await waitFor(() => sent().length, 'the message');
  assert.deepEqual([sent(), pictures.names(), u.input.value], [[['first words', 'one.png']], ['two.png'], '']);
  u.send.click(); await waitFor(() => sent().length === 2, 'the next message');
  assert.deepEqual(sent()[1], ['', 'two.png']);
});

test('Send waits until every picture is read', async t => {
  const u = fixture(t), pictures = heldReads(u);
  u.input.value = 'with both'; u.input.dispatchEvent(new u.dom.window.Event('input'));
  pictures.pick('one.png'); pictures.pick('two.png'); await pictures.finish();
  u.send.click(); await flush();
  assert.equal(u.document.querySelector('[role="alert"]').textContent, 'Wait for the images to finish loading before sending.');
  assert.equal(u.calls.length, 0);
  await pictures.finish(); u.send.click();
  await waitFor(() => u.calls.some(call => call.type === 'sendTurn'), 'the message');
  assert.equal(u.calls.find(call => call.type === 'sendTurn').args[2].length, 2);
});

test('a picture that is never read leaves after a minute and says so, the rest of the draft stays', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const u = fixture(t), pictures = heldReads(u);
  u.input.value = 'words'; u.input.dispatchEvent(new u.dom.window.Event('input'));
  pictures.pick('one.png'); await pictures.finish();
  pictures.pick('two.png'); await flush(); await u.controller.dispose();
  t.mock.timers.tick(60000); await flush();
  const back = mountComposer({ host: u.document.querySelector('#host'), transcript: u.thread, streamId: 'fixture:chat',
    drafts: u.drafts, cc: u.cc, chatStore: u.chatStore, env: u.env, recorder: u.recorder });
  t.after(() => back.dispose());
  const state = () => [u.input.value, pictures.names(), u.document.querySelector('[role="alert"]').textContent];
  assert.deepEqual(state(), ['words', ['one.png'], 'This image could not be read.']);
  await pictures.finish();
  assert.deepEqual(state(), ['words', ['one.png'], 'This image could not be read.'], 'a late result changes nothing');
  u.send.click(); await waitFor(() => u.calls.some(call => call.type === 'sendTurn'), 'the message');
  assert.deepEqual(u.calls.find(call => call.type === 'sendTurn').args[2].map(item => item.name), ['one.png']);
});

test('several pictures of one pick are read at once, so that one minute is enough for all', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const u = fixture(t), pictures = heldReads(u), picker = u.document.querySelector('[data-next-file-input]');
  u.input.value = 'words'; u.input.dispatchEvent(new u.dom.window.Event('input'));
  Object.defineProperty(picker, 'files', { configurable: true, value: ['one.png', 'two.png', 'three.png'].map(name => new u.dom.window.File([name], name, { type: 'image/png' })) });
  picker.dispatchEvent(new u.dom.window.Event('change')); await flush();
  await pictures.finish(1);
  t.mock.timers.tick(60000); await flush();
  assert.deepEqual(pictures.names(), ['two.png']);
  u.send.click(); await waitFor(() => u.calls.some(call => call.type === 'sendTurn'), 'the message');
  assert.deepEqual(u.calls.find(call => call.type === 'sendTurn').args[2].map(item => item.name), ['two.png']);
});

test('a registered message accepted under another account clears only its own draft', async t => {
  let accept;
  const drafts = createAccountDrafts(), u = fixture(t, { drafts, registered: { verify: async () => {} } });
  u.chatStore.sendTurn = (_stream, _text, _images, { registered }) => { accept = registered.onAdmitted; return 'optimistic'; };
  const write = words => { u.input.value = words; u.input.dispatchEvent(new u.dom.window.Event('input')); };
  drafts.name('first'); write('words of one');
  u.send.click(); await waitFor(() => accept, 'the message');
  drafts.name('second'); write('words of two');
  accept(); await flush();
  assert.equal(u.input.value, 'words of two');
  drafts.name('first'); drafts.name('second');
  assert.equal(u.input.value, 'words of two');
  drafts.name('first');
  assert.equal(u.input.value, '');
});

test('pictures of two accounts are read side by side, also when the box closed before the first name', async t => {
  const drafts = createAccountDrafts(), u = fixture(t, { drafts }), pictures = heldReads(u);
  const open = () => { const box = mountComposer({ host: u.document.querySelector('#host'), transcript: u.thread, streamId: 'fixture:chat',
    drafts, cc: u.cc, chatStore: u.chatStore, env: u.env, recorder: u.recorder }); t.after(() => box.dispose()); };
  u.input.value = 'early'; u.input.dispatchEvent(new u.dom.window.Event('input'));
  pictures.pick('one.png'); await flush(); await u.controller.dispose();
  drafts.name('first'); drafts.name('second'); open();
  assert.deepEqual([u.input.value, pictures.names()], ['', []]);
  pictures.pick('two.png'); await pictures.finish(1); await pictures.finish();
  assert.deepEqual([u.input.value, pictures.names()], ['', ['two.png']]);
  drafts.name('first');
  assert.deepEqual([u.input.value, pictures.names()], ['early', ['one.png']]);
});

test('a reply whose account changes while it is checked uploads nothing and goes back to its own account', async t => {
  let checked;
  const reply = { connected: () => true, check: () => new Promise(resolve => { checked = () => resolve(true); }) };
  const drafts = createAccountDrafts(), u = fixture(t, { drafts, replyTarget: () => reply }), pictures = heldReads(u);
  drafts.name('first');
  u.input.value = 'words of one'; u.input.dispatchEvent(new u.dom.window.Event('input'));
  pictures.pick('one.png'); await pictures.finish();
  u.send.click(); await waitFor(() => checked, 'the check of the reply');
  drafts.name('second'); checked();
  for (let i = 0; i < 20; i++) await flush();
  assert.deepEqual(u.calls, []);
  assert.deepEqual([u.input.value, pictures.names()], ['', []]);
  assert.equal(u.document.querySelector('[data-next-upload]').hidden, true, 'the box of the other account shows no upload');
  drafts.name('first');
  assert.deepEqual([u.input.value, pictures.names()], ['words of one', ['one.png']]);
  assert.equal(u.document.querySelector('[role="alert"]').textContent, 'The account changed. Check your message and send again.');
});
