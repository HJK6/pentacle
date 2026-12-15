'use strict';

// Identifiers on a report card and a secret card are not words the reader sees: drawn through cardOf in a
// zone other than UTC, a clock-like asset id and secret name come out byte for byte, so the report that opens
// and the name that is saved are the ones the agent wrote. Only the card's blocks and deadline are converted.

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const model = require('../renderer/next/question_card_model');

const FIXTURES = path.join(__dirname, '..', 'services', 'chat-stream-v2', 'tests', 'fixtures');
const cardsOf = file => JSON.parse(fs.readFileSync(path.join(FIXTURES, file), 'utf8')).cards[0];
const REPORT = cardsOf('typed_cards_report_v1.json');
const SECRET = cardsOf('secret_card_v1.json');

function notification(source, change) {
  const card = JSON.parse(JSON.stringify(source.card));
  change(card);
  return {
    notification_id: 'notice-times', producer: 'agent_question.v1', state: 'open', severity: 'info',
    created_at: '2026-12-15T10:00:00Z', title: source.title, body: source.body,
    question: { question_id: 'q-times', producer_stream_id: 'fixture:v2-lead', response_mode: source.response_mode,
      options: source.options, state: 'open', answer: null, allow_custom: true, card },
  };
}

function inZone(zone, run) {
  const held = process.env.TZ;
  process.env.TZ = zone;
  try {
    assert.notEqual(new Date('2026-12-15T10:00:00Z').getTimezoneOffset(), 0, `${zone} is not UTC here`);
    run();
  } finally {
    if (held === undefined) delete process.env.TZ; else process.env.TZ = held;
  }
}

for (const zone of ['America/Chicago', 'Asia/Kolkata']) {
  test(`a clock-like asset id and secret name are not converted in ${zone}`, () => {
    inZone(zone, () => {
      const report = model.cardOf(notification(REPORT, card => { card.report.asset_id = 'status 16:00 UTC'; }));
      assert.ok(report, 'the report card is read');
      assert.equal(report.report.asset_id, 'status 16:00 UTC');
      assert.equal(report.report.stream_id, REPORT.card.report.stream_id);

      const secret = model.cardOf(notification(SECRET, card => { card.secret.name = 'status-16-00-utc'; }));
      assert.ok(secret, 'the secret card is read');
      assert.equal(secret.secret.name, 'status-16-00-utc');
    });
  });
}
