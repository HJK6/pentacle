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
  'src/services/laneProjects.ts': '92efcda8e171b6e29303be462252d92a0207e1cd',
  'src/services/lanesMap.ts': 'b1fb49e47aa1d557c335ee811c92c87c63b5967a',
  'src/services/readableLanes.ts': '8eb6eb3bacdc18c436a1cae5d921b9f182b1fe0c',
  'src/types/laneViewTypes.ts': '8553501a13eae89bffe7393dc7223bd780875a16',
  'tests/laneProjects.test.ts': 'cff44d36d26bc408648f54ff87e7a27db125e67b',
  'tests/lanesMap.test.ts': '5067bfe9102e2c26cd9eeee5cbf0fe61b9c2d273',
  'tests/readableLanes.test.ts': '8f19aaa44798a5e471c3e51331a3c834f1133c9c',
  'tests/sharedLanesPin.test.ts': null,
  'tests/support/lanesMapExhaustive.ts': '4a33334275a54a4050081fd21e90d2cc786eb2e9',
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
  assert.equal(Object.keys(SHARED).length, 9);
  assert.ok(Object.keys(SHARED).every(path => !path.startsWith('/') && !path.includes('..')));
});
