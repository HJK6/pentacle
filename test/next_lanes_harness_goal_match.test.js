'use strict';

const assert = require('node:assert/strict');
const test = require('node:test');
const harness = require('./e2e/lib/next_lanes_harness');

const { matchesOptionalGoalId } = harness;

test('omitted goalId is a wildcard while explicit null matches only lane-level reads', () => {
  assert.equal(matchesOptionalGoalId({}, null), true);
  assert.equal(matchesOptionalGoalId({}, 'fixture-goal'), true);

  assert.equal(matchesOptionalGoalId({ goalId: null }, null), true);
  assert.equal(matchesOptionalGoalId({ goalId: null }, undefined), true);
  assert.equal(matchesOptionalGoalId({ goalId: null }, 'fixture-goal'), false);

  assert.equal(matchesOptionalGoalId({ goalId: 'fixture-goal' }, 'fixture-goal'), true);
  assert.equal(matchesOptionalGoalId({ goalId: 'fixture-goal' }, 'other-goal'), false);
  assert.equal(matchesOptionalGoalId({ goalId: 'fixture-goal' }, null), false);
});

test('a hold rule holds a slices read only when it names withSlices', () => {
  const { holdsSlicesRead } = harness;
  assert.equal(typeof holdsSlicesRead, 'function', 'the harness exports its slices matcher');
  assert.equal(holdsSlicesRead({ membersLimit: 1 }, { membersLimit: 1, withSlices: true }), false);
  assert.equal(holdsSlicesRead({ membersLimit: 1 }, { membersLimit: 1 }), true);
  assert.equal(holdsSlicesRead({ withSlices: true }, { membersLimit: 1, withSlices: true }), true);
  assert.equal(holdsSlicesRead({ withSlices: true }, { membersLimit: 1 }), false);
});
