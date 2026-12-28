import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';

import { parseQuestionCard } from '../src/index.ts';

const FIXTURE = path.join(__dirname, '..', '..', 'services', 'agent-orch', 'tests', 'fixtures', 'typed_cards_v1.json');
const SHA = 'b'.repeat(64);
const CARDS = JSON.parse(fs.readFileSync(FIXTURE, 'utf8')).cards as any[];

// The question as the daemon delivers it: `card` and options with their extras.
function delivered(card: any) {
  const seeded = JSON.parse(JSON.stringify(card).replaceAll('0'.repeat(64), SHA));
  return { response_mode: seeded.response_mode, options: seeded.options, card: seeded.card };
}

function variant(id: string, change: (question: any) => void) {
  const question = delivered(CARDS.find((card) => card.id === id));
  change(question);
  return question;
}

test('the twelve fixture cards are read', () => {
  assert.equal(CARDS.length, 12);
  for (const card of CARDS) {
    const model = parseQuestionCard(delivered(card));
    assert.ok(model, `${card.id} should read`);
    assert.equal(model.kind, card.card.kind);
  }
});

test('a design card is read with or without the daemon-added current flag', () => {
  assert.ok(parseQuestionCard(variant('review', (q) => { q.card.design.current = false; })));
  assert.ok(parseQuestionCard(variant('review', (q) => { q.card.design.current = null; })));
  assert.equal(parseQuestionCard(variant('review', (q) => { q.card.design.current = 'yes'; })), null);
});

test('malformed cards read as nothing', () => {
  const refused: [string, string, (q: any) => void][] = [
    ['unknown version', 'spend', (q) => { q.card.v = 2; }],
    ['unknown kind', 'spend', (q) => { q.card.kind = 'poll'; }],
    ['unknown subkind', 'spend', (q) => { q.card.subkind = 'wire'; }],
    ['unknown card key', 'spend', (q) => { q.card.extra = 1; }],
    ['unknown block type', 'spend', (q) => { q.card.blocks[0] = { type: 'video' }; }],
    ['block with a missing key', 'spend', (q) => { delete q.card.blocks[0].caption; }],
    ['block with a wrong value type', 'limit', (q) => { q.card.blocks[0].value = '79'; }],
    ['meter out of range', 'limit', (q) => { q.card.blocks[0].value = 101; }],
    ['link that is not https', 'send', (q) => { q.card.blocks[1].url = 'http://example.com/a'; }],
    ['text over the limit', 'spend', (q) => { q.card.blocks[0].value = 'x'.repeat(25); }],
    ['text that is not one line', 'spend', (q) => { q.card.blocks[0].caption = 'a\nb'; }],
    ['unknown option extra', 'spend', (q) => { q.options[0].tone = 'loud'; }],
    ['recommended that names no option', 'spend', (q) => { q.card.recommended = 'maybe'; }],
    ['recommended on a check', 'check', (q) => { q.card.recommended = q.options[0].value; }],
    ['entry with initial out of range', 'limit', (q) => { q.options[2].entry.initial = 150; }],
    ['group of one', 'permission', (q) => { q.options[1].group = 'Another'; }],
    ['input kind without input', 'input', (q) => { delete q.card.input; }],
    ['input kind with options', 'input', (q) => { q.options = [{ label: 'a', value: 'a' }]; }],
    ['review without design', 'review', (q) => { delete q.card.design; }],
    ['review with two options', 'review', (q) => { q.options.push({ label: 'b', value: 'b' }); }],
    ['design id outside the rule', 'review', (q) => { q.card.design.project_id = 'Bad Id'; }],
    ['routine with three options', 'routine', (q) => { q.options.push({ label: 'c', value: 'c' }); }],
    ['wrong response mode for the kind', 'spend', (q) => { q.response_mode = 'free_text'; }],
    ['blob with an unknown mime', 'decision-pictures', (q) => { q.options[0].image.blob.mime = 'image/gif'; }],
    ['pictures on some options only', 'decision-pictures', (q) => { delete q.options[0].image; }],
  ];
  for (const [name, id, change] of refused) {
    assert.equal(parseQuestionCard(variant(id, change)), null, name);
  }
});

test('nothing to read gives nothing', () => {
  assert.equal(parseQuestionCard(null), null);
  assert.equal(parseQuestionCard({ options: [] }), null);
  assert.equal(parseQuestionCard({ card: 'spend', options: [] }), null);
});

test('phone-only view card accepts only the complete public daemon metadata', () => {
  const question = () => ({ response_mode: 'single_choice', options: [{ label: 'Don’t show', value: 'not_shown' }] as unknown[], card: {
    v: 1, kind: 'input', subkind: 'secret_view', secret_view: {
      store: 'ssm', name: '/example/Name-1', asker_stream_id: 'host:agent',
      asker_generation: 'generation', asker_display_name: 'Agent', created_at: 1000, expires_at: 1600,
    },
  } });
  const fixture = JSON.parse(fs.readFileSync(path.join(__dirname, 'fixtures/secret_view_names_v1.json'), 'utf8'));
  for (const name of fixture.accepted) {
    const q = question();
    q.card.secret_view.name = name;
    assert.equal(parseQuestionCard(q)?.secret_view?.name, name);
  }
  for (const name of fixture.refused) {
    const q = question();
    q.card.secret_view.name = name;
    assert.equal(parseQuestionCard(q), null);
  }
  const changes: Array<(q: any) => void> = [
    q => { q.card.secret_view.name = 'example'; },
    q => { q.card.secret_view.name = '/example//name'; },
    q => { q.card.secret_view.name = '/example/name\n'; },
    q => { q.card.secret_view.name = '/' + 'x'.repeat(1011); },
    q => { q.card.secret_view.store = 'other'; },
    q => { delete q.card.secret_view.asker_generation; },
    q => { q.card.secret_view.asker_stream_id = 'agent'; },
    q => { q.card.secret_view.expires_at += 1; },
    q => { q.card.secret_view.expires_at = '1600'; },
    q => { q.card.secret_view.extra = true; },
    q => { q.card.blocks = []; },
    q => { q.options = []; },
    q => { q.options = [{ label: 'Skip', value: 'skip' }]; },
    q => { delete q.options; },
    q => { q.response_mode = 'free_text'; },
    q => { q.card.kind = 'decision'; },
  ];
  for (const change of changes) {
    const q = question(); change(q);
    assert.equal(parseQuestionCard(q), null);
  }
});

test('limits count Unicode code points', () => {
  const question = variant('spend', (q) => { q.card.blocks[0].value = '😀'.repeat(24); });
  assert.ok(parseQuestionCard(question));
  assert.equal(parseQuestionCard(variant('spend', (q) => { q.card.blocks[0].value = '😀'.repeat(25); })), null);
});

const REPORT = JSON.parse(fs.readFileSync(
  path.join(__dirname, '..', '..', 'services', 'agent-orch', 'tests', 'fixtures', 'typed_cards_report_v1.json'), 'utf8')).cards[0];

function report(change: (question: any) => void = () => {}) {
  const question = delivered(REPORT);
  change(question);
  return question;
}

test('a report review card is read', () => {
  const model = parseQuestionCard(report());
  assert.ok(model);
  assert.equal(model.subkind, 'report');
  assert.deepEqual(model.report, { asset_id: 'host-migration-report', stream_id: 'fixture:v2-fixture01', revision: 1,
    title: 'Host migration report' });
});

test('malformed report cards read as nothing', () => {
  const refused: [string, (q: any) => void][] = [
    ['report without the subkind', (q) => { delete q.card.subkind; }],
    ['subkind without the report', (q) => { delete q.card.report; }],
    ['report and design', (q) => { q.card.design = CARDS.find((card) => card.id === 'review').card.design; }],
    ['report on another kind', (q) => { q.card.kind = 'decision'; }],
    ['report subkind on approval', (q) => { q.card.kind = 'approval'; delete q.card.report; }],
    ['two options', (q) => { q.options.pop(); }],
    ['options out of order', (q) => { q.options.reverse(); }],
    ['a recommended answer', (q) => { q.card.recommended = 'accept'; }],
    ['multi choice', (q) => { q.response_mode = 'multi_choice'; }],
    ['revision zero', (q) => { q.card.report.revision = 0; }],
    ['revision as text', (q) => { q.card.report.revision = '1'; }],
    ['stream id without a session', (q) => { q.card.report.stream_id = 'fixture'; }],
    ['title over 80', (q) => { q.card.report.title = 'x'.repeat(81); }],
    ['empty asset id', (q) => { q.card.report.asset_id = ''; }],
    ['an unknown report key', (q) => { q.card.report.url = 'https://example.com'; }],
  ];
  for (const [name, change] of refused) assert.equal(parseQuestionCard(report(change)), null, name);
  assert.ok(parseQuestionCard(report((q) => { q.card.report.title = 'é'.repeat(80); })));
});

// Secret entry cards (spec_pentacle__secure_input_question_card_2026_12, items 4, 5 and 19): names only,
// a single choice of the one decline, never a text box.
const SECRETS = JSON.parse(fs.readFileSync(
  path.join(__dirname, '..', '..', 'services', 'agent-orch', 'tests', 'fixtures', 'secret_card_v1.json'), 'utf8')).cards as any[];

function secretCard(id = 'secret', change: (question: any) => void = () => {}) {
  const question = delivered(SECRETS.find((card) => card.id === id));
  change(question);
  return question;
}

test('a secret entry card is read, with one field or two', () => {
  const one = parseQuestionCard(secretCard());
  assert.ok(one);
  assert.equal(one.kind, 'input');
  assert.equal(one.subkind, 'secret');
  assert.deepEqual(one.secret, { name: 'cloudflare/api-token', used_by: 'DNS updates for example.org',
    fields: [{ id: 'token', label: 'API token', secret: true, placeholder: 'Paste the token' }] });
  const two = parseQuestionCard(secretCard('secret-login'));
  assert.ok(two);
  assert.deepEqual(two.secret?.fields.map((field) => [field.id, field.secret]), [['user', false], ['password', true]]);
});

test('malformed secret cards read as nothing', () => {
  const refused: [string, (q: any) => void][] = [
    ['secret without the subkind', (q) => { delete q.card.subkind; }],
    ['subkind without the secret', (q) => { delete q.card.secret; }],
    ['secret on another kind', (q) => { q.card.kind = 'decision'; }],
    ['secret subkind on approval', (q) => { q.card.kind = 'approval'; delete q.card.secret; }],
    ['an input beside the fields', (q) => { q.card.input = { type: 'text' }; }],
    ['a recommended answer', (q) => { q.card.recommended = 'none'; }],
    ['free text', (q) => { q.response_mode = 'free_text'; q.options = []; }],
    ['no decline', (q) => { q.options = []; }],
    ['a second option', (q) => { q.options.push({ label: 'Later', value: 'later' }); }],
    ['another decline value', (q) => { q.options[0].value = 'no'; }],
    ['another decline label', (q) => { q.options[0].label = 'No'; }],
    ['a decline with a description', (q) => { q.options[0].description = 'x'; }],
    ['a design beside it', (q) => { q.card.design = CARDS.find((card) => card.id === 'review').card.design; }],
    ['an upper-case name', (q) => { q.card.secret.name = 'Cloudflare/token'; }],
    ['five name parts', (q) => { q.card.secret.name = 'a/b/c/d/e'; }],
    ['an empty name part', (q) => { q.card.secret.name = 'a//b'; }],
    ['a name part over 40', (q) => { q.card.secret.name = `a${'b'.repeat(40)}`; }],
    ['used_by over 60', (q) => { q.card.secret.used_by = 'x'.repeat(61); }],
    ['no fields', (q) => { q.card.secret.fields = []; }],
    ['three fields', (q) => { q.card.secret.fields.push({ id: 'b', label: 'B', secret: true }, { id: 'c', label: 'C', secret: true }); }],
    ['no secret field', (q) => { q.card.secret.fields[0].secret = false; }],
    ['secret as text', (q) => { q.card.secret.fields[0].secret = 'true'; }],
    ['a duplicate field id', (q) => { q.card.secret.fields.push({ ...q.card.secret.fields[0] }); }],
    ['a field id over 24', (q) => { q.card.secret.fields[0].id = 'a'.repeat(25); }],
    ['a field id every object already has', (q) => { q.card.secret.fields[0].id = 'constructor'; }],
    ['a label over 40', (q) => { q.card.secret.fields[0].label = 'x'.repeat(41); }],
    ['a placeholder over 40', (q) => { q.card.secret.fields[0].placeholder = 'x'.repeat(41); }],
    ['a value on the card', (q) => { q.card.secret.fields[0].value = 'x'; }],
    ['an unknown secret key', (q) => { q.card.secret.prefix = '/x/'; }],
  ];
  for (const [name, change] of refused) assert.equal(parseQuestionCard(secretCard('secret', change)), null, name);
  assert.ok(parseQuestionCard(secretCard('secret', (q) => { q.card.secret.name = 'a/b/c/d'; })));
});
