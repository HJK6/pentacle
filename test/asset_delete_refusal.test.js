'use strict';

// Closing a report's tab deletes it, unless a question card is open on it (report_card_open): then the
// tab stays and the refusal names the question.

const test = require('node:test');
const assert = require('node:assert/strict');
const { assetDeleteRefusal } = require('../renderer/asset_delete_refusal');

test('a report_card_open refusal names the question; other replies are not refusals of this kind', () => {
  assert.equal(assetDeleteRefusal({ ok: false, error: 'report_card_open', question_id: 'q-7', title: 'Accept the migration report?' }),
    'This report has an open question, “Accept the migration report?”. Answer it first, then close the report.');
  assert.equal(assetDeleteRefusal({ ok: false, error: 'report_card_open', question_id: 'q-7' }),
    'This report has an open question. Answer it first, then close the report.');
  assert.equal(assetDeleteRefusal({ ok: false, error: 'asset_not_found' }), null);
  assert.equal(assetDeleteRefusal({ ok: true }), null);
  assert.equal(assetDeleteRefusal(null), null);
});

test('the tab is put back and the refusal shown when the delete is refused', () => {
  const source = require('node:fs').readFileSync(require('node:path').join(__dirname, '..', 'renderer', 'app.js'), 'utf8');
  const body = source.slice(source.indexOf('async function deleteSlotAsset'), source.indexOf('function removeAssetFromBucket'));
  assert.match(body, /const refusal = assetDeleteRefusal\(reply\);/);
  assert.match(body, /restoreSlotAsset\(slot, streamId, assetId, assetKey\)/);
  assert.match(body, /showToast\(refusal, \{ type: 'error' \}\)/);
});
