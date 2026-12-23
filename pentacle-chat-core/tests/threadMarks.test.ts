import { test } from 'node:test';
import assert from 'node:assert/strict';
import { threadMarks } from '../src/services/threadMarks';

test('the full authorized population has unique marks even beyond the seven original shapes', () => {
  const ids = Array.from({ length: 30 }, (_, index) => `thr-${String(index).padStart(4, '0')}`);
  const marks = threadMarks(ids);
  assert.equal(marks.size, ids.length);
  assert.equal(new Set(marks.values()).size, ids.length);
  assert.deepEqual(threadMarks([...ids].reverse().concat(ids[0])), marks);
  assert.ok([...marks.values()].every(path => path.startsWith('M')));
});
