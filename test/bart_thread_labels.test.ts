import test from 'node:test';
import assert from 'node:assert/strict';
import { JSDOM } from 'jsdom';
import { renderBartInputLabels, renderBartThreadReply, type BartThreadLabel } from '../renderer/src/shared_transcript_view';

const music: BartThreadLabel = { id: 'thr-music', title: 'Music composer', mark: 'M2 10c2.5-6 4.5-6 6 0s3.5 6 6 0', hue: 'violet', writable: true };
const trip: BartThreadLabel = { id: 'thr-trip', title: 'Weekend in Taos', mark: 'M2 12c2-8 10-8 12 0', hue: 'pink', writable: false };
const parent = { text: 'Can I see both tracks together on my phone?', sourceKey: JSON.stringify(['example:assistant', 'input-1']) };
const read = (html: string) => new JSDOM(html).window.document;

test('Bart input has a name for a single thread, ordered accessible marks for multiple and no empty placeholder', () => {
  assert.equal(renderBartInputLabels([]), '');
  const single = read(renderBartInputLabels([music]));
  assert.equal(single.querySelector('button')?.textContent, music.title);
  assert.equal(single.querySelector('button')?.getAttribute('data-bart-thread-open'), music.id);
  const multiple = read(renderBartInputLabels([trip, music]));
  assert.deepEqual([...multiple.querySelectorAll('button')].map(b => b.getAttribute('data-bart-thread-open')), [trip.id, music.id]);
  assert.equal(multiple.body.textContent, '');
  assert.deepEqual([...multiple.querySelectorAll('button')].map(b => b.title), [trip.title, music.title]);
  assert.equal(multiple.querySelector('path')?.getAttribute('d'), trip.mark);
  assert.equal(read(renderBartInputLabels([music], true)).body.textContent, '');
});

test('Bart reply shows an exact quote and separate writable reply action, with unquoted name fallback', () => {
  const html = renderBartThreadReply(music, parent, '<p>One grid makes it easy.</p>');
  const doc = read(html);
  assert.equal(doc.querySelector('.bart-thread-reply-header')?.textContent, '“' + parent.text + '”↶');
  assert.equal(doc.querySelector('[data-bart-thread-source]')?.getAttribute('data-bart-thread-source'), parent.sourceKey);
  assert.equal(doc.querySelector('[data-bart-thread-reply]')?.getAttribute('data-bart-thread-reply'), music.id);
  assert.equal(doc.querySelector('.bart-thread-reply-body')?.textContent, 'One grid makes it easy.');
  const fallback = read(renderBartThreadReply(trip, null, '<p>The cabin has Wi-Fi.</p>'));
  assert.equal(fallback.querySelector('.bart-thread-reply-header')?.textContent, trip.title);
  assert.equal(fallback.querySelector('[data-bart-thread-source]'), null);
  assert.equal(fallback.querySelector('[data-bart-thread-reply]'), null);
});

test('thread title, mark, source identity and quote are escaped in label markup', () => {
  const title = '<script>bad</script>';
  const doc = read(renderBartThreadReply({ ...music, title, mark: '"><script>bad</script>', hue: 'not-a-hue' }, { text: title, sourceKey: '" onclick="bad()' }, '<p>Answer</p>'));
  assert.equal(doc.querySelector('script'), null);
  assert.equal(doc.querySelector('[onclick]'), null);
  assert.equal(doc.querySelector('.bart-thread-quote')?.textContent, '“' + title + '”');
  assert.equal(doc.querySelector('.bart-thread-reply')?.getAttribute('style'), '--bart-thread-lane:var(--dim)');
});
