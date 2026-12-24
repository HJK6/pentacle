'use strict';

// Synthetic devices only. A recording never starts in a page nobody sees.
const { test } = require('node:test');
const assert = require('node:assert/strict');
const { JSDOM } = require('jsdom');
const { mountComposer } = require('../renderer/next/composer');
const { createBrowserRecorder } = require('../renderer/web_voice');
const { deferred, fakeMicrophone, setHidden } = require('./helpers/fake_microphone');

const HIDDEN = 'Recording did not start because the page was hidden.';
const flush = async (turns = 4) => { for (let i = 0; i < turns; i++) await new Promise(resolve => setImmediate(resolve)); };

function fixture(t, { recorder } = {}) {
  const dom = new JSDOM('<!doctype html><body><div id="host"></div><div id="other"></div><div id="thread"></div></body>', { pretendToBeVisual: true });
  const document = dom.window.document;
  const { env: microphone, media, opened, resumes, recorders } = fakeMicrophone();
  const calls = [];
  let id = 0;
  const env = { ...microphone, crypto: { randomUUID: () => `take-${++id}` },
    PentacleChatCore: { MAX_CHAT_ATTACHMENTS: 5 }, setInterval: () => 0, clearInterval() {} };
  const cc = {
    async chatUploadBlob() { calls.push('upload'); return { ok: true, blob_sha: 'a'.repeat(64) }; },
    async chatTranscribeBlob() { calls.push('transcribe'); return { ok: true, text: 'words' }; },
  };
  const chatStore = { getState: () => ({ sessions: [] }), sendTurn() { calls.push('send'); return 'sent'; } };
  const drafts = new Map(), boxes = [];
  const mount = (host = 'host', streamId = 'fixture:chat') => {
    const box = mountComposer({ host: document.getElementById(host), transcript: document.getElementById('thread'),
      streamId, drafts, cc, chatStore, env, recorder });
    boxes.push(box); return box;
  };
  t.after(async () => { for (const box of boxes) await box.dispose(); dom.window.close(); });
  const at = (selector, host = 'host') => document.querySelector(`#${host} ${selector}`);
  return { document, media, calls, opened, resumes, recorders, mount, at,
    show: hidden => setHidden(document, hidden),
    error: () => at('.next-composer-error:not([hidden])')?.textContent ?? '',
    nothingRecorded(box) {
      assert.equal(box.snapshot().voicePhase, 'idle');
      assert.ok(opened.every(track => track.stopped), 'the microphone is closed');
      assert.deepEqual(recorders, [], 'no recorder started');
      assert.deepEqual(calls, []);
      assert.equal(document.querySelector('[data-next-voice-pending]'), null);
    } };
}

test('a page hidden while the microphone starts records nothing', async t => {
  const start = deferred(), did = [];
  const u = fixture(t, { recorder: { start: () => start.promise, async discard() { did.push('discard'); },
    async stop() { did.push('stop'); return { blob: new Blob(['audio']), durationS: 1 }; } } });
  const box = u.mount();
  u.at('[data-next-mic]').click();
  u.show(true);
  start.resolve(); await flush();
  assert.equal(box.snapshot().voicePhase, 'idle');
  assert.deepEqual([did, u.calls], [['discard'], []]);
  u.show(false);
  assert.equal(u.error(), HIDDEN);
});

for (const [when, step] of [['before the microphone opens', 'open'], ['while audio is starting', 'resume']]) {
  test(`hidden ${when}: the stream ends and the draft stays`, async t => {
    const u = fixture(t), box = u.mount();
    u.at('[data-next-message]').value = 'Unsent words';
    u.media[step] = deferred();
    u.at('[data-next-mic]').click(); await flush();
    assert.equal(u.opened[0].stopped, false);
    u.show(true); await flush();
    // An open stream does not wait for the audio context.
    assert.equal(u.opened[0].stopped, step === 'resume');
    u.media[step].resolve(); await flush();
    u.nothingRecorded(box);
    assert.equal(u.resumes.length, step === 'resume' ? 1 : 0);
    u.show(false);
    assert.equal(u.error(), HIDDEN);
    assert.equal(u.at('[data-next-message]').value, 'Unsent words');
    assert.equal(u.at('[data-next-voice-panel]').hidden, true);
  });

  test(`a box closed ${when} ends the stream and says nothing`, async t => {
    const u = fixture(t), box = u.mount();
    u.media[step] = deferred();
    u.at('[data-next-mic]').click(); await flush();
    void box.dispose(); await flush();
    assert.equal(u.opened[0].stopped, step === 'resume');
    u.media[step].resolve(); await flush();
    u.nothingRecorded(box);
    assert.equal(u.document.querySelector('.next-composer-error'), null);
  });

  test(`a recording cancelled ${when} says nothing`, async t => {
    const u = fixture(t), box = u.mount();
    u.media[step] = deferred();
    u.at('[data-next-mic]').click(); await flush();
    u.at('[data-next-voice-cancel]').click(); u.show(true); await flush();
    u.media[step].resolve(); await flush();
    u.nothingRecorded(box);
    u.show(false);
    assert.equal(u.error(), '');
  });
}

test('a page that is visible again in time records as before', async t => {
  const u = fixture(t), box = u.mount();
  u.media.open = deferred();
  u.at('[data-next-mic]').click(); await flush();
  u.show(true); u.show(false);
  u.media.open.resolve(); await flush();
  assert.equal(box.snapshot().voicePhase, 'recording');
  assert.equal(u.recorders.length, 1); assert.equal(u.opened[0].stopped, false);
  assert.equal(u.error(), '');
});

test('a stream that ended while audio started stays ended when the page is back early', async t => {
  const u = fixture(t), box = u.mount();
  u.media.resume = deferred();
  u.at('[data-next-mic]').click(); await flush();
  u.show(true); u.show(false);
  u.media.resume.resolve(); await flush();
  u.nothingRecorded(box);
  assert.equal(u.error(), HIDDEN);
});

test('another box can record after a hidden start, even while its audio still waits', async t => {
  const u = fixture(t), first = u.mount(), second = u.mount('other', 'fixture:other');
  u.media.resume = deferred();
  u.at('[data-next-mic]').click(); await flush();
  u.show(true); await flush();
  assert.equal(first.snapshot().voicePhase, 'idle');
  u.media.resume = null; u.show(false);
  u.at('[data-next-mic]', 'other').click(); await flush();
  assert.equal(second.snapshot().voicePhase, 'recording');
  assert.deepEqual(u.opened.map(track => track.stopped), [true, false]);
});

test('the recorder asks once more when audio runs, also when nobody told it to ask again', async () => {
  const { env, media, opened, recorders } = fakeMicrophone();
  let allowed = true;
  media.resume = deferred();
  const start = createBrowserRecorder(env).start(() => allowed);
  await flush();
  allowed = false; media.resume.resolve();
  await assert.rejects(start, /no longer allowed/);
  assert.equal(opened[0].stopped, true);
  assert.deepEqual(recorders, []);
});
