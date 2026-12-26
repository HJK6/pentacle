// Videos in chat on Web: drawing, the player made on a tap, its states, and a
// playing film surviving row redraws.
import test, { type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import fixture from '../pentacle-chat-core/tests/fixtures/chat_video_attachment_v1.json';
import { JSDOM } from 'jsdom';
import { ChatStoreController } from '../renderer/src/chat_store_controller';
import { hydrateVideoAttachments, renderTranscriptTimelineHtml, replaceTranscriptHtml } from '../renderer/src/shared_transcript_view';

const film = fixture.valid[0].attachment;
const tall = fixture.valid[1].attachment;
const stream = 'fixture:assistant';
const STILL_B64 = Buffer.from('synthetic still').toString('base64');

function agentEvent(seq: number, text: string, attachments: any[] = []) {
  return { stream_id: stream, host: 'fixture', session_name: 'assistant', provider: 'composite', daemon_seq: seq,
    kind: 'ASSIST_TEXT', text, timestamp: `2026-01-01T00:00:0${seq}Z`, message_id: `publication:fixture-${seq}`,
    attachments, raw: { assistant_composite: true } };
}

function setup(t: TestContext) {
  const dom = new JSDOM('<!doctype html><body><div id="root"></div></body>', { url: 'https://web.fixture/next/' });
  const win = dom.window as any;
  const calls = { play: [] as any[], pause: [] as any[], fetch: [] as any[], blobs: [] as string[] };
  win.HTMLMediaElement.prototype.play = function () { calls.play.push(this); this.dispatchEvent(new win.Event('play')); return Promise.resolve(); };
  win.HTMLMediaElement.prototype.pause = function () { calls.pause.push(this); };
  win.HTMLMediaElement.prototype.load = function () {};
  win.Element.prototype.getClientRects = function () { return this.closest('[hidden]') ? [] : [{}]; };
  const originalCC = Object.getOwnPropertyDescriptor(globalThis, 'cc');
  const originalFetch = globalThis.fetch;
  (globalThis as any).cc = { chatFetchBlob: async (key: string) => { calls.blobs.push(key); return { ok: true, content_b64: STILL_B64 }; } };
  let headStatus = 200;
  (globalThis as any).fetch = async (url: string, init: any) => { calls.fetch.push([url, init?.method]); return { status: headStatus }; };
  const controller = new ChatStoreController();
  controller.applyFrame({ type: 'snapshot', events: [], sessions: [{ stream_id: stream, host: 'fixture', session_name: 'assistant', provider: 'composite', online: true }], drafts: {} } as any);
  const root = win.document.getElementById('root')!;
  t.after(async () => {
    // The renderer watches one document. Let it release this page's players
    // before the next case mounts a fresh page.
    root.replaceChildren();
    await tick();
    controller.dispose();
    win.close();
    if (originalCC) Object.defineProperty(globalThis, 'cc', originalCC);
    else delete (globalThis as any).cc;
    globalThis.fetch = originalFetch;
  });
  function html() {
    const detail = controller.selectSessionDetail(stream, { includeTools: true, includeSystem: true, visibleCount: 120, includeDraft: false });
    return renderTranscriptTimelineHtml(detail as any, undefined, { streamId: stream } as any);
  }
  function paint(markup = html()) { replaceTranscriptHtml(root as any, markup); hydrateVideoAttachments(root as any); }
  function send(event: any) { controller.applyFrame({ type: 'chat.event', event } as any); }
  return { win, root, calls, paint, html, send, setHead: (s: number) => { headStatus = s; } };
}

const tick = () => new Promise(resolve => setTimeout(resolve, 0));

test('a film draws as its still, play button, name, length, size and Save, with nothing fetched from the route', async t => {
  const s = setup(t);
  s.send(agentEvent(1, 'Here is the new film.', [film]));
  s.paint();
  await tick();
  const card = s.root.querySelector<HTMLElement>('.slot-chat-video')!;
  assert.ok(card, 'expected a film card');
  assert.equal(card.dataset.videoId, film.upload_id);
  assert.equal(card.querySelector('.slot-chat-video-name')!.textContent, 'pentacle-wide.mp4');
  assert.equal(card.querySelector('.slot-chat-video-meta')!.textContent, '1:00 · 33 MB');
  const save = card.querySelector<HTMLAnchorElement>('.slot-chat-video-save')!;
  assert.equal(save.getAttribute('href'), `/api/chat/video/${film.upload_id}?download=1`);
  assert.equal(save.getAttribute('download'), 'pentacle-wide.mp4');
  assert.ok(card.querySelector('.slot-chat-video-play'));
  assert.equal(card.querySelector('video'), null, 'no player before the tap');
  assert.deepEqual(s.calls.blobs, [film.still.key], 'the still loads by its key like a chat picture');
  assert.match(card.querySelector<HTMLImageElement>('.slot-chat-video-still')!.src, /^data:image\/jpeg;base64,/);
  assert.deepEqual(s.calls.fetch, []);
});

test('a malformed film is drawn as the unsupported attachment and the chat still renders', t => {
  const s = setup(t);
  s.send(agentEvent(1, 'broken film', [{ ...film, upload_id: 'vid-x' }]));
  s.send(agentEvent(2, 'next message'));
  s.paint();
  assert.equal(s.root.querySelector('.slot-chat-video'), null);
  assert.ok(s.root.querySelector('.slot-chat-media-unsupported'));
  assert.match(s.root.textContent || '', /next message/);
});

test('the first tap makes one plain player with browser controls, preload none and the still as poster', async t => {
  const s = setup(t);
  s.send(agentEvent(1, 'film', [film]));
  s.paint();
  await tick();
  const card = s.root.querySelector<HTMLElement>('.slot-chat-video')!;
  card.querySelector<HTMLButtonElement>('.slot-chat-video-play')!.click();
  const videos = card.querySelectorAll('video');
  assert.equal(videos.length, 1);
  const video = videos[0] as HTMLVideoElement;
  assert.ok(video.hasAttribute('controls'));
  assert.equal(video.getAttribute('preload'), 'none');
  assert.equal(video.getAttribute('src'), `/api/chat/video/${film.upload_id}`);
  assert.match(video.getAttribute('poster') || '', /^data:image\/jpeg;base64,/);
  assert.deepEqual(s.calls.play, [video]);
  assert.ok(card.hasAttribute('data-video-live'));
});

test('a playing film survives a new message, a status change on its row and new text without being detached', async t => {
  const s = setup(t);
  s.send(agentEvent(1, 'Here is the new film.', [film]));
  s.paint();
  await tick();
  s.root.querySelector<HTMLButtonElement>('.slot-chat-video-play')!.click();
  const video = s.root.querySelector('video')!;
  // A synchronous re-adoption can empty a removed ancestor before the
  // observer fires. Remember the original chain, including the player itself.
  const chain = new Set<Node>();
  for (let node: Node | null = video; node && node !== s.root; node = node.parentNode) chain.add(node);
  let detached = false;
  const observer = new s.win.MutationObserver((records: MutationRecord[]) => {
    for (const record of records) for (const node of record.removedNodes) {
      if (chain.has(node)) detached = true;
    }
  });
  observer.observe(s.root, { childList: true, subtree: true });
  t.after(() => observer.disconnect());
  s.send(agentEvent(2, 'A new message arrives.'));
  s.paint();
  const status = s.html().replace(/<\/article>/, '<div class="slot-chat-send-status is-sent">Sent</div></article>');
  assert.notEqual(status, s.html(), 'the status change must alter the film row markup');
  s.paint(status);
  s.paint(s.html().replace('Here is the new film.', 'Here is the new film, edited.'));
  await tick();
  assert.equal(s.root.querySelector('video'), video, 'the same player node stays');
  assert.ok(video.isConnected);
  assert.equal(detached, false, 'the player was never taken out of the page');
  assert.equal(s.calls.play.length, 1, 'it never starts again');
  assert.deepEqual(s.calls.pause, []);
  assert.match(s.root.textContent || '', /A new message arrives\./);
  assert.match(s.root.textContent || '', /edited/);
});

test('starting a film pauses the other one', async t => {
  const s = setup(t);
  s.send(agentEvent(1, 'two films', [film, tall]));
  s.paint();
  await tick();
  const [first, second] = [...s.root.querySelectorAll<HTMLElement>('.slot-chat-video')];
  first.querySelector<HTMLButtonElement>('.slot-chat-video-play')!.click();
  second.querySelector<HTMLButtonElement>('.slot-chat-video-play')!.click();
  assert.ok(s.calls.pause.includes(first.querySelector('video')));
  assert.ok(!s.calls.pause.includes(second.querySelector('video')));
});

test('leaving the chat stops the film', async t => {
  const s = setup(t);
  s.send(agentEvent(1, 'film', [film]));
  s.paint();
  await tick();
  s.root.querySelector<HTMLButtonElement>('.slot-chat-video-play')!.click();
  const video = s.root.querySelector('video')!;
  s.root.replaceChildren();
  await tick();
  assert.ok(s.calls.pause.includes(video));
  assert.equal(video.getAttribute('src'), null, 'the stopped film lets go of the route');
});

// The 410 answer is remembered for the page, so each case uses its own film.
async function failedTap(t: TestContext, status: number, code = 2, attachment = film) {
  const s = setup(t);
  s.setHead(status);
  s.send(agentEvent(1, 'film', [attachment]));
  s.paint();
  await tick();
  const card = s.root.querySelector<HTMLElement>('.slot-chat-video')!;
  card.querySelector<HTMLButtonElement>('.slot-chat-video-play')!.click();
  const video = card.querySelector('video')!;
  Object.defineProperty(video, 'error', { value: { code } });
  video.dispatchEvent(new s.win.Event('error'));
  await tick(); await tick();
  return { s, card };
}

test('503: "Not available right now", and the next tap tries again', async t => {
  const { s, card } = await failedTap(t, 503);
  assert.equal(card.querySelector('.slot-chat-video-status')!.textContent, 'Not available right now');
  assert.equal(card.querySelector('video'), null);
  assert.ok(card.querySelector('.slot-chat-video-save'));
  card.querySelector<HTMLButtonElement>('.slot-chat-video-play')!.click();
  assert.ok(card.querySelector('video'), 'a new player on the next tap');
  assert.deepEqual(s.calls.fetch, [[`/api/chat/video/${film.upload_id}`, 'HEAD']]);
});

test('a browser that cannot decode the film says so and keeps Save', async t => {
  const { card } = await failedTap(t, 200, 4, tall);
  assert.equal(card.querySelector('.slot-chat-video-status')!.textContent, 'This browser cannot play this video. Save it to watch it.');
  assert.ok(card.querySelector('.slot-chat-video-save'));
  assert.equal(card.querySelector('video'), null);
});

test('410 (asked after 503 and decode cases): "No longer stored", with no play button and no Save, also after a redraw', async t => {
  const { s, card } = await failedTap(t, 410);
  assert.equal(card.querySelector('.slot-chat-video-status')!.textContent, 'No longer stored');
  assert.equal(card.querySelector('.slot-chat-video-play'), null);
  assert.equal(card.querySelector('.slot-chat-video-save'), null);
  s.root.replaceChildren();
  s.paint();
  const again = s.root.querySelector<HTMLElement>('.slot-chat-video')!;
  assert.equal(again.querySelector('.slot-chat-video-play'), null);
  assert.equal(again.querySelector('.slot-chat-video-status')!.textContent, 'No longer stored');
});
