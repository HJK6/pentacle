import test from 'node:test';
import assert from 'node:assert/strict';
import { THREAD_FACT_LABELS, threadFactLabel } from '../src/index';

test('a saved fact has one label, and a replaced decision says so', () => {
  assert.deepEqual([THREAD_FACT_LABELS.objective, THREAD_FACT_LABELS.decision, THREAD_FACT_LABELS.superseded], ['Objective set', 'Decision', 'Superseded']);
  assert.equal(threadFactLabel({ kind: 'objective' }), 'Objective set');
  assert.equal(threadFactLabel({ kind: 'scope' }), 'Scope set');
  assert.equal(threadFactLabel({ kind: 'decision', active: true }), 'Decision');
  assert.equal(threadFactLabel({ kind: 'decision', active: false }), 'Superseded');
  assert.equal(threadFactLabel({ kind: 'check' }), undefined);
  assert.equal(threadFactLabel({ kind: 'progress' }), undefined);
});
