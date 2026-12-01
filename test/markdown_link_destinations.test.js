'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const markdown = import('../pentacle-chat-core/src/services/markdown.ts');

function links(blocks, out = []) {
  for (const block of blocks) {
    const visit = nodes => {
      for (const node of nodes || []) {
        if (node.type === 'link') out.push(node.href);
        if (node.children) visit(node.children);
      }
    };
    visit(block.children);
    if (block.items) for (const row of block.items) visit(row);
    if (block.header) for (const cell of block.header) visit(cell);
    if (block.rows) for (const row of block.rows) for (const cell of row) visit(cell);
  }
  return out;
}

test('shared markdown parser supports Codex file destinations and keeps code inert', async () => {
  const { parseMarkdown } = await markdown;
  const source = [
    '[angle](</Volumes/T7/review data/report.xlsx>)',
    '[escaped](/tmp/review\\ data/a\\(b\\).csv)',
    '[encoded](/tmp/name%23revision%3F.csv)',
    '[drive](C:/Users/operator/Review%20Data.xlsx)',
    '[external](https://example.test/guide)',
    '`[inline code](/tmp/inline.xlsx)`',
    '```md',
    '[fenced](/tmp/fenced.xlsx)',
    '```',
  ].join('\n');
  assert.deepEqual(links(parseMarkdown(source)), [
    '/Volumes/T7/review%20data/report.xlsx',
    '/tmp/review%20data/a(b).csv',
    '/tmp/name%23revision%3F.csv',
    'C:/Users/operator/Review%20Data.xlsx',
    'https://example.test/guide',
  ]);
});
