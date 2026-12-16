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
  'src/services/lanesMap.ts': 'dc5968f0c49682383f222c436dac76ad13f7f0cb',
  'src/services/readableLanes.ts': 'efa04504a7a9dae348074fd999928dcca17c4a36',
  'src/types/laneViewTypes.ts': 'c8205ca38dfa8920db432535090ea8d8be6b39fb',
  'tests/laneProjects.test.ts': 'cff44d36d26bc408648f54ff87e7a27db125e67b',
  'tests/lanesMap.test.ts': 'caae09e8859cadcfee0b0d06adeca81b7b934630',
  'tests/readableLanes.test.ts': 'd09d1629893c8592afab0d851f29dff7b480591a',
  'tests/sharedLanesPin.test.ts': null,
  'tests/support/lanesMapExhaustive.ts': '7656a4a108f4a46c94cafe60b5b8f2d653dd669b',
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
