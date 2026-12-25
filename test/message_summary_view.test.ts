import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { JSDOM } from 'jsdom';
import { ChatStoreController } from '../renderer/src/chat_store_controller';
import { renderTranscriptItemHtml, renderTranscriptTimelineHtml, replaceTranscriptHtml } from '../renderer/src/shared_transcript_view';

const STREAM = 'peer:ordinary-chat';
const WORDS = 'Line one of what I said.\nAnd <b>a second line</b> that the summary drops.';
const SUMMARY = { text: 'Say where it stands.\nKeep <it> simple.', revision: 1 };

function item(extra: Record<string, unknown> = {}) {
  return {
    id: 'fixture', timestampLabel: '', label: '', tone: 'user', provider: 'claude', source: '',
    text: WORDS, kind: 'USER', isUser: true, eventCase: 'user-message', displayRule: 'bubble:user', ...extra,
  } as never;
}

function mounted(t: { after: (fn: () => void) => void }, first: Record<string, unknown>) {
  const dom = new JSDOM('<div><div id="thread"></div></div>');
  t.after(() => dom.window.close());
  const host = dom.window.document.querySelector<HTMLElement>('#thread')!;
  const paint = (extra: Record<string, unknown> = first) => replaceTranscriptHtml(host,
    renderTranscriptTimelineHtml({ streamId: STREAM, transcriptItems: [item(extra)] } as never));
  paint();
  const one = <T extends Element = HTMLElement>(selector: string) => host.querySelector<T>(selector)!;
  const press = () => one('[data-summary-flip]').dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true }));
  // What the reader sees: hidden parts removed.
  const shown = (selector: string) => {
    const copy = one(selector).cloneNode(true) as Element;
    copy.querySelectorAll('[hidden]').forEach(node => node.remove());
    return copy.textContent;
  };
  return { host, paint, one, press, shown, dom };
}

test('a message without a summary is unchanged: no icon and no word', t => {
  const view = mounted(t, {});
  assert.equal(view.one('[data-summary-flip]'), null);
  assert.doesNotMatch(view.host.textContent!, /Summarized/);
  assert.equal(renderTranscriptItemHtml(item()), renderTranscriptItemHtml(item({ summary: undefined })));
  assert.equal(view.one('article').className, 'slot-chat-row is-user');
});

test('a summarized bubble shows only the points, with the word and the icon outside it', t => {
  const view = mounted(t, { summary: SUMMARY });
  const points = [...view.host.querySelectorAll('.slot-chat-summary-bubble li')].map(node => node.textContent);
  assert.deepEqual(points, ['Say where it stands.', 'Keep <it> simple.']);
  assert.equal(view.shown('.slot-chat-summary-bubble'), points.join(''), 'nothing is added inside the bubble');
  assert.equal(view.one('.slot-chat-summary-bubble .slot-chat-summary-tag'), null);
  assert.equal(view.one('.slot-chat-summary-bubble [data-summary-flip]'), null);
  assert.equal(view.one('.slot-chat-summary-tag').hidden, false);
  assert.equal(view.one('.slot-chat-summary-tag').textContent, 'Summarized');
  assert.equal(view.one('[data-summary-flip]').getAttribute('aria-pressed'), 'false');
  assert.equal(view.one('article it'), null);
});

test('the icon shows the exact words in the same bubble and returns to the summary', t => {
  const view = mounted(t, { summary: SUMMARY });
  view.press();
  assert.equal(view.shown('.slot-chat-summary-bubble'), WORDS);
  assert.equal(view.one('.slot-chat-summary-tag').hidden, true);
  assert.equal(view.one('[data-summary-flip]').getAttribute('aria-pressed'), 'true');
  assert.equal(view.one('[data-summary-flip] .is-full').hasAttribute('hidden'), true);
  assert.equal(view.one('[data-summary-flip] .is-unfull').hasAttribute('hidden'), false);
  view.press();
  assert.equal(view.one('.slot-chat-summary-original').hidden, true);
  assert.equal(view.one('.slot-chat-summary-points').hidden, false);
  assert.equal(view.one('.slot-chat-summary-tag').hidden, false);
  assert.equal(view.one('[data-summary-flip] .is-unfull').hasAttribute('hidden'), true);
});

test('an opened bubble stays open when its row is redrawn, and a new mount starts closed', t => {
  const view = mounted(t, { summary: SUMMARY });
  view.press();
  view.paint({ summary: SUMMARY, receiptCaption: 'sent' });
  assert.equal(view.shown('.slot-chat-summary-original'), WORDS);
  assert.equal(view.one('[data-summary-flip]').getAttribute('aria-pressed'), 'true');
  view.press();
  assert.equal(view.one('.slot-chat-summary-original').hidden, true, 'one click still toggles once');
  assert.equal(mounted(t, { summary: SUMMARY }).one('.slot-chat-summary-original').hidden, true);
});

test('a pane that was held open from the top is released when another transcript is drawn in it', t => {
  const view = mounted(t, { summary: SUMMARY });
  view.press();
  view.host.style.paddingTop = '120px';
  view.host.style.justifyContent = 'flex-start';
  view.host.dataset.summaryHeld = 'true';
  view.paint({ summary: SUMMARY });
  assert.equal(view.host.style.paddingTop, '120px', 'held while the bubble stays open');
  replaceTranscriptHtml(view.host, renderTranscriptTimelineHtml({ streamId: 'peer:other', transcriptItems: [item()] } as never));
  assert.equal(view.host.style.paddingTop, '');
  assert.equal(view.host.style.justifyContent, '');
});

test('a summary arriving on a drawn bubble replaces the words in place', t => {
  const view = mounted(t, {});
  const article = view.one('article');
  view.paint({ summary: SUMMARY });
  assert.equal(view.one('article'), article);
  assert.equal(view.host.querySelectorAll('article').length, 1);
  view.press();
  assert.equal(view.shown('.slot-chat-summary-bubble'), WORDS);
});

test('copy takes his words, and voice and picture details stay in the bubble', t => {
  const view = mounted(t, { summary: SUMMARY, voice: { duration_s: 75 } });
  assert.equal(view.one<HTMLElement>('.slot-chat-message-copy').dataset.copyText, WORDS);
  assert.match(view.one('.slot-chat-summary-bubble .slot-chat-voice-caption').textContent!, /1:15/);
});

test('the icon is the Web client\'s own expand and collapse icon', () => {
  const entry = fs.readFileSync('renderer/next/entry.js', 'utf8');
  const paths = (svg: string) => [...svg.matchAll(/ d="([^"]+)"/g)].map(match => match[1]);
  const icons = (name: string) => paths(entry.match(new RegExp(`\\n  ${name}: '(<svg[^']+)'`))![1]);
  const doc = new JSDOM(renderTranscriptItemHtml(item({ summary: SUMMARY }))).window.document;
  assert.deepEqual(paths(doc.querySelector('.is-full')!.outerHTML), icons('full'));
  assert.deepEqual(paths(doc.querySelector('.is-unfull')!.outerHTML), icons('unfull'));
});

test('the store applies the pushed frame to an ordinary chat and keeps it across a snapshot', t => {
  const controller = new ChatStoreController();
  t.after(() => controller.dispose());
  const sessions = [{ stream_id: STREAM, host: 'peer', session_name: 'ordinary-chat', provider: 'claude' }];
  controller.applyFrame({ type: 'snapshot', connected: true, events: [], sessions });
  controller.applyFrame({ type: 'stream_events', stream_id: STREAM, events: [{ host: 'peer', provider: 'claude',
    stream_id: STREAM, session_name: 'ordinary-chat', daemon_seq: 5, timestamp: '2026-12-23T12:00:00Z',
    kind: 'USER', text: WORDS, request_id: 'send-9' }] });
  const row = () => controller.selectSessionDetail(STREAM)!.transcriptItems.find(entry => entry.isUser)!;
  const before = row();
  let notified = 0;
  controller.subscribe(() => { notified++; });
  const events = controller.getState().events;
  controller.applyFrame({ type: 'message.summary', stream_id: STREAM, message_id: 'send-9', summary: SUMMARY });
  assert.equal(notified, 1);
  assert.equal(controller.getState().events, events, 'no history reload and no new event');
  assert.notEqual(row(), before);
  assert.deepEqual(row().summary, SUMMARY);
  controller.applyFrame({ type: 'snapshot', connected: true, events: [], sessions });
  assert.deepEqual(row().summary, SUMMARY);
  // A change may have been missed while the daemon was away: the next history read decides.
  controller.applyFrame({ type: '__reconnect', generation: 1 });
  assert.equal(row().summary, undefined);
});
