'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { resolveLinkedFilePath, extractRenderedAssistantFileLinks } = require('../lib/local_file_links.cjs');

test('local file destinations decode path data while preserving existing Web routes and links', () => {
  assert.equal(resolveLinkedFilePath('/Volumes/T7/review%20data/report.xlsx'),
    '/Volumes/T7/review data/report.xlsx');
  assert.equal(resolveLinkedFilePath('/tmp/name%23revision%3F.csv'), '/tmp/name#revision?.csv');
  assert.equal(resolveLinkedFilePath('C%3A/Users/operator/Review%20Data.xlsx'),
    '/mnt/c/Users/operator/Review Data.xlsx');
  assert.equal(resolveLinkedFilePath('C:/Users/operator/Review.xlsx'), '/mnt/c/Users/operator/Review.xlsx');
  assert.equal(resolveLinkedFilePath('https://example.test/report.xlsx'), null);
  assert.equal(resolveLinkedFilePath('#worksheet'), null);
  assert.equal(resolveLinkedFilePath('/api/health'), null);
  assert.equal(resolveLinkedFilePath('/designs/project'), null);
  assert.equal(resolveLinkedFilePath('//server/share/report.xlsx'), null);
});

test('file link ordinals follow rendered assistant prose and skip code and non-prose rows', () => {
  const text = [
    'Open [one](/tmp/one.xlsx) and [two](</tmp/a review.csv>).',
    '',
    '`[code](/tmp/code.xlsx)` stays text and [external](https://example.test).',
    '',
    '```md',
    '[fenced](/tmp/fenced.xlsx)',
    '```',
    '',
    'Ran cat [hidden](/tmp/command.xlsx)',
    '',
    'Visible [three](/tmp/three.xlsx)',
  ].join('\n');
  assert.deepEqual(extractRenderedAssistantFileLinks(text), [
    '/tmp/one.xlsx', '/tmp/a review.csv', '/tmp/three.xlsx',
  ]);
});

test('native drive paths map to the source host WSL drive mount', () => {
  assert.deepEqual(extractRenderedAssistantFileLinks('[drive](C:/Users/a%20b/source.xlsx)'),
    ['/mnt/c/Users/a b/source.xlsx']);
  assert.deepEqual(extractRenderedAssistantFileLinks('[drive](D:\\Users\\a\\source.xlsx)'),
    ['/mnt/d/Users/a/source.xlsx']);
});

test('table link ordinals follow the links the Markdown renderer actually creates', () => {
  const text = '| [split](/tmp/a|b.csv) | [visible](/tmp/visible.csv) |\n|---|---|---|';
  assert.deepEqual(extractRenderedAssistantFileLinks(text), ['/tmp/visible.csv']);
});
