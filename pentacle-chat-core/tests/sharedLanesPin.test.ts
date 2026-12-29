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
  'src/services/readableLanes.ts': '58346412545103b94c990e9f0c11d409dd268618',
  'src/types/laneViewTypes.ts': '0d33b4b1c25362fae923c7340bc47f3a87638d19',
  'tests/fixtures/item-status-cases.json': '6a178d28630b2f85e7146081f12666d3085b000a',
  'tests/laneProjects.test.ts': 'cff44d36d26bc408648f54ff87e7a27db125e67b',
  'tests/laneSlices.test.ts': '85b58b81bbd5759d78f188a5c8f8d8d25cd370ac',
  'tests/lanesMap.test.ts': 'fbd519553240085598fed8ab42c1cf776358f80d',
  'tests/readableLanes.test.ts': '4b47e90599b146682496ffa36b6ee01457e9691c',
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
  assert.equal(Object.keys(SHARED).length, 13);
  assert.ok(Object.keys(SHARED).every(path => !path.startsWith('/') && !path.includes('..')));
});
