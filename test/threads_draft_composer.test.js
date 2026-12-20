'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { JSDOM } = require('jsdom');
const { mountComposer } = require('../renderer/next/composer');

test('draft-only mounted composer cannot send, upload, open attachment picker or start voice', async t => {
  const dom = new JSDOM('<div id="host"></div><div id="transcript"></div>');
  const document = dom.window.document, calls = [], drafts = new Map();
  const controller = mountComposer({ host: document.querySelector('#host'), transcript: document.querySelector('#transcript'),
    streamId: 'fixture:must-not-send', draftKey: 'thread:fixture', draftOnly: true, drafts, env: dom.window,
    chatStore: { sendTurn() { calls.push('send'); } },
    cc: { chatUploadBlob() { calls.push('upload'); }, chatTranscribeBlob() { calls.push('transcribe'); } },
    recorder: { start() { calls.push('record'); }, setInterruptionHandler() {} },
  });
  t.after(async () => { await controller.dispose(); dom.window.close(); });
  const input = document.querySelector('[data-next-message]');
  input.value = '  unchanged\ninput  '; input.dispatchEvent(new dom.window.Event('input', { bubbles: true }));
  const picker = document.querySelector('[data-next-file-input]'); picker.click = () => calls.push('picker');
  document.querySelector('[data-next-attach]').click();
  document.querySelector('[data-next-mic]').click();
  document.querySelector('[data-next-send]').click();
  document.querySelector('form').dispatchEvent(new dom.window.Event('submit', { bubbles: true, cancelable: true }));
  input.dispatchEvent(new dom.window.KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }));
  const paste = new dom.window.Event('paste', { bubbles: true, cancelable: true });
  Object.defineProperty(paste, 'clipboardData', { value: { items: [], files: [new dom.window.File(['x'], 'x.png', { type: 'image/png' })] } });
  input.dispatchEvent(paste);
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(calls, []);
  assert.equal(controller.snapshot().draft, '  unchanged\ninput  ');
  assert.equal(controller.snapshot().attachmentCount, 0);
  assert.equal(document.querySelector('[data-next-send]').disabled, true);
  assert.equal(document.querySelector('[data-next-attach]').disabled, true);
  assert.equal(document.querySelector('[data-next-mic]').disabled, true);
});
