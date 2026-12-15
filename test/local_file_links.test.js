'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { buildWebTranscriptDisplayBody, resolveLinkedFilePath, extractRenderedAssistantFileAnchorTargets } = require('../lib/local_file_links.cjs');

test('local file destinations decode path data while preserving existing Web routes and links', () => {
  assert.equal(resolveLinkedFilePath('/Volumes/T7/review%20data/report.xlsx'),
    '/Volumes/T7/review data/report.xlsx');
  assert.equal(resolveLinkedFilePath('/tmp/name%23revision%3F.csv'), '/tmp/name#revision?.csv');
  assert.equal(resolveLinkedFilePath('C%3A/Users/operator/Review%20Data.xlsx'),
    '/mnt/c/Users/operator/Review Data.xlsx');
  assert.equal(resolveLinkedFilePath('C:/examples/Review.xlsx'), '/mnt/c/examples/Review.xlsx');
  assert.equal(resolveLinkedFilePath('https://example.test/report.xlsx'), null);
  assert.equal(resolveLinkedFilePath('#worksheet'), null);
  assert.equal(resolveLinkedFilePath('/api/health'), null);
  assert.equal(resolveLinkedFilePath('/designs/project'), null);
  assert.equal(resolveLinkedFilePath('//server/share/report.xlsx'), null);
});

test('assistant file targets come from rendered Markdown anchors and skip code and suppressed rows', () => {
  const text = [
    'Open [one](/tmp/one.xlsx) and [two](</tmp/a review.csv>).',
    '',
    '`[code](/tmp/code.xlsx)` stays text and [external](https://example.test).',
    '',
    '```md',
    '[fenced](/tmp/fenced.xlsx)',
    '```',
    '',
    'Messages to be submitted after next tool call [queued](/tmp/queued.xlsx)',
    '',
    'Visible [three](/tmp/three.xlsx)',
  ].join('\n');
  assert.deepEqual(extractRenderedAssistantFileAnchorTargets(text), [
    '/tmp/one.xlsx', '/tmp/a%20review.csv', '/tmp/three.xlsx',
  ]);
});

test('native drive paths map to the source host WSL drive mount', () => {
  assert.deepEqual(extractRenderedAssistantFileAnchorTargets('[drive](C:/Users/a%20b/source.xlsx)'),
    ['C:/Users/a%20b/source.xlsx']);
  assert.deepEqual(extractRenderedAssistantFileAnchorTargets('[drive](D:\\examples\\source.xlsx)'),
    ['D:\\examples\\source.xlsx']);
});

test('table targets follow the links the Markdown renderer actually creates', () => {
  const text = '| [split](/tmp/a|b.csv) | [visible](/tmp/visible.csv) |\n|---|---|---|';
  assert.deepEqual(extractRenderedAssistantFileAnchorTargets(text), ['/tmp/visible.csv']);
});

test('emphasis containing an asterisk filename yields only the visible Markdown anchor target', () => {
  const text = '*[earlier](/tmp/a*b.csv)* [intended](/tmp/intended.csv)';
  assert.deepEqual(extractRenderedAssistantFileAnchorTargets(text), ['/tmp/intended.csv']);
});

test('a path mentioned only as ordinary prose is not a local-file anchor', () => {
  assert.deepEqual(extractRenderedAssistantFileAnchorTargets('Open /tmp/private.csv when ready.'), []);
});

test('Web root, login and socket links keep their app routes', () => {
  for (const href of ['/', '/login', '/login/', '/cc']) assert.equal(resolveLinkedFilePath(href), null, href);
  assert.equal(resolveLinkedFilePath('/loginx/report.csv'), '/loginx/report.csv');
  assert.deepEqual(extractRenderedAssistantFileAnchorTargets('[Home](/) and [file](/tmp/a.csv)'), ['/tmp/a.csv']);
});

test('a literal percent sign beside encoded characters opens the named file', () => {
  assert.deepEqual(extractRenderedAssistantFileAnchorTargets('[x](</tmp/100% done.csv>)'), ['/tmp/100%%20done.csv']);
  assert.equal(resolveLinkedFilePath('/tmp/100%%20done.csv'), '/tmp/100% done.csv');
  assert.equal(resolveLinkedFilePath('/tmp/50%off%C3%A9.csv'), '/tmp/50%offé.csv');
});

test('balanced parentheses stay inside a bare destination', () => {
  assert.deepEqual(extractRenderedAssistantFileAnchorTargets('Open [x](/tmp/report(1).csv) now.'), ['/tmp/report(1).csv']);
  assert.deepEqual(extractRenderedAssistantFileAnchorTargets('Open [x](/tmp/a(b) now.'), ['/tmp/a(b']);
});

test('a drive-letter link carries its drive mount; a POSIX link does not', () => {
  const { localFileActions } = buildWebTranscriptDisplayBody({ kind: 'ASSIST_TEXT', displayRule: 'bubble:assistant',
    tone: 'assistant', text: '[d](D:/reports/a.csv) [m](/mnt/d/reports/a.csv)' });
  assert.deepEqual(localFileActions, [
    { href: 'D:/reports/a.csv', destination: '/mnt/d/reports/a.csv', mount: '/mnt/d' },
    { href: '/mnt/d/reports/a.csv', destination: '/mnt/d/reports/a.csv' },
  ]);
});
