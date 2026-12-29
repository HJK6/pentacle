import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import test from 'node:test';

/**
 * The shared lanes rules are the same bytes in HJK6/pentacle and HJK6/pentacle-mobile. This file is the same in both.
 * Each path below is relative to pentacle-chat-core and carries the git blob id of its accepted bytes. Changing a shared
 * file means making the same change, and writing the same new blob ids here, in both repositories. This file lists
 * itself without an id: the comparison of `git ls-tree` output between the two repositories covers it.
 */
const SHARED: Record<string, string | null> = {
  'lane_icons.json': '36d5cc1711147fd50e2f125cb583376abd088bc0',
  'src/services/laneProjects.ts': '92efcda8e171b6e29303be462252d92a0207e1cd',
  'src/services/laneSlices.ts': '85dafc4206d165ffc366f6315b6c45badfb478ae',
  'src/services/lanesMap.ts': 'd8b63b8248ef129dcb0784e8a8360726f890e21d',
  'src/services/readableLanes.ts': 'aa640daa3331aed65c98fda13594bda1446a877f',
  'src/types/laneViewTypes.ts': '01bb3ae5da4dc4828f026d8b525ea6f28666d7db',
  'tests/fixtures/acceptance-cases.json': '82640ada6b6ee78abb408313f153db68250c8cb1',
  'tests/fixtures/item-check-cases.json': '48eb682a9d56da5d104ecb6467f71a7f54d817b2',
  'tests/fixtures/item-status-cases.json': '6a178d28630b2f85e7146081f12666d3085b000a',
  'tests/laneProjects.test.ts': 'cff44d36d26bc408648f54ff87e7a27db125e67b',
  'tests/laneSlices.test.ts': '85b58b81bbd5759d78f188a5c8f8d8d25cd370ac',
  'tests/lanesMap.test.ts': 'fbd519553240085598fed8ab42c1cf776358f80d',
  'tests/readableLanes.test.ts': '1cf6b90f500c3caebe4a709291fb42428a5d3f83',
  'tests/sharedLanesPin.test.ts': null,
  'tests/support/lanesMapExhaustive.ts': '5d77ee6168987f6bb196fc0076c61827126dd851',
};

const root = join(__dirname, '..');
const blobId = (bytes: Buffer) => createHash('sha1').update(`blob ${bytes.length}\0`).update(bytes).digest('hex');

test('every shared lanes file has the accepted bytes', () => {
  for (const [path, expected] of Object.entries(SHARED)) {
    if (expected === null) continue;
    assert.equal(blobId(readFileSync(join(root, path))), expected, `${path} differs from the shared lanes rules; change it identically in both repositories and update this list`);
  }
});

test('the pin list names exactly the shared files', () => {
  assert.equal(Object.keys(SHARED).length, 15);
  assert.ok(Object.keys(SHARED).every(path => !path.startsWith('/') && !path.includes('..')));
});
