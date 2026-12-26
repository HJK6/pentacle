'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { JSDOM } = require('jsdom');
const { readTimelinePage, readAssistantHistoryPage } = require('../renderer/next/threads_read_model');
const { mountChat } = require('../renderer/next/chat');
const { installSharedChatView } = require('./fixtures/shared_chat_view.cjs');
const wire = require('../pentacle-chat-core/tests/fixtures/thread-wire-v1.json');
const film = require('../pentacle-chat-core/tests/fixtures/chat_video_attachment_v1.json').valid[0].attachment;

function timeline(patch = {}) {
  const reply = { ...wire.timeline.entries[0], attachments: [film], ...patch };
  return { ...wire.timeline, entries: [reply, ...wire.timeline.entries.slice(1)] };
}

test('a published thread video reaches the shared player with or without a caption', t => {
  const { window } = new JSDOM('<main></main>');
  const host = window.document.querySelector('main');
  installSharedChatView(window);
  const chat = mountChat(host);
  t.after(() => { chat.destroy(); window.close(); });

  for (const text of ['Watch this.', '']) {
    chat.ledger({ history: readTimelinePage(timeline({ text })).entries });
    const card = host.querySelector('.slot-chat-assistant-card .slot-chat-video');
    assert.ok(card, 'missing video card for full thread publication');
    assert.equal(card.dataset.videoId, film.upload_id);
    assert.equal(card.querySelector('.slot-chat-video-still').dataset.stillKey, film.still.key);
    assert.ok(card.querySelector('.slot-chat-video-play'));
    assert.equal(card.querySelector('video'), null);
    assert.equal(card.querySelector('.slot-chat-video-save').getAttribute('href'),
      '/api/chat/video/' + film.upload_id + '?download=1');
  }
});

test('thread video projection preserves the existing limits on other reply media and history', () => {
  for (const patch of [{ full_text: false }, { source_missing: true },
    { attachments: [{ key: film.still.key, mime: 'image/png' }] },
    { attachments: [{ key: film.key, mime: 'application/pdf', size: 128 }] }]) {
    assert.equal(readTimelinePage(timeline(patch)).entries[0].attachments, undefined);
  }
  const earlier = { ...timeline(), type: 'thread_ledger.assistant.home.history.ok',
    stream_id: 'fixture:assistant', source_thread_id: wire.show.thread_id };
  assert.equal(readAssistantHistoryPage(earlier, earlier.source_thread_id, earlier.stream_id).entries[0].attachments, undefined);
});
