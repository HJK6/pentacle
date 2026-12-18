'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { execFileSync } = require('node:child_process');
const { promisify } = require('node:util');
const execFile = promisify(require('node:child_process').execFile);

// Run the writer in a child so both the design CLI and the candidate's real
// agent-orch see only the gate's home, seeded producer and loopback daemon.
async function scenario({ runtime, python, fixture, report }) {
  const scratch = runtime.fixtureScratch;
  assert.ok(scratch && runtime.fixtureDaemonPort && runtime.fixtureTokens?.[fixture?.streamId], 'isolated question producer required');
  const bin = path.join(scratch, 'retention-bin');
  fs.mkdirSync(bin);
  fs.writeFileSync(path.join(bin, 'agent-orch'), '#!/bin/sh\nexec "$PENTACLE_PYTHON" -m agent_orch.cli "$@"\n', { mode: 0o755 });
  const services = path.resolve(__dirname, '../../services');
  const { stdout } = await execFile(process.execPath, [__filename, scratch], {
    timeout: 120000,
    env: {
      HOME: path.join(scratch, 'home'), PATH: [bin, path.dirname(process.execPath), process.env.PATH].join(path.delimiter),
      PYTHONPATH: [services, path.join(services, 'agent-orch')].join(path.delimiter),
      PYTHONDONTWRITEBYTECODE: '1', PENTACLE_PYTHON: python,
      AGENT_ORCH_HOST_ID: fixture.host, AGENT_ORCH_WS_URL: `ws://127.0.0.1:${runtime.fixtureDaemonPort}`,
      AGENT_ORCH_STREAM_ID: fixture.streamId, AGENT_ORCH_STREAM_TOKEN_FILE: path.join(scratch, fixture.sessionName + '.token'),
      PENTACLE_DESIGN_LIBRARY_ROOT: path.join(scratch, 'retention-library'),
    },
  });
  report.ok('Design review feedback holds the original and iterations until approval', true, JSON.parse(stdout));
}

async function journey(root) {
  const library = path.join(root, 'retention-library');
  assert.equal(process.env.PENTACLE_DESIGN_LIBRARY_ROOT, library);
  assert.match(process.env.AGENT_ORCH_WS_URL, /^ws:\/\/127\.0\.0\.1:\d+$/);
  const fixture = require('../fixtures/design_library.cjs');
  const { run } = require('../../scripts/design-library.cjs');
  const project = 'retention', drop = path.join(root, 'retention-drop');
  const ids = {}, steps = [];
  const check = (step, expected) => {
    const actual = fs.readdirSync(path.join(library, 'projects', project, 'revisions')).sort();
    assert.deepEqual(actual, expected.split(' ').map(key => ids[key]).sort(), step);
    steps.push({ step, retained: expected });
  };
  // Only screenshot encoding is synthetic. Use the production list reader
  // and the gate daemon for every publish, review, answer and final prune.
  const { hooks } = fixture.browser();
  const publish = async (name, expected) => {
    fixture.pages(drop, { id: project, views: { screen: fixture.page(name) },
      designs: [{ id: 'web', title: 'Web', nodes: [{ type: 'screen', view: 'screen' }] }] });
    const result = await run(['publish', '--drop', drop, '--staging', path.join(root, 'retention-stage'),
      '--out', path.join(root, 'record-' + name)], hooks);
    assert.equal(result.current, true);
    assert.equal(result.pruned.refused, undefined);
    ids[name] = result.revision_id;
    check(name, expected);
  };
  const prompt = (...args) => JSON.parse(execFileSync('agent-orch', ['prompt', ...args], { encoding: 'utf8', timeout: 20000 }));
  const ask = (name, expected) => {
    const id = 'retention-' + name.toLowerCase();
    const result = prompt('ask', '--kind', 'review', '--question-id', id, '--title', 'Review ' + name,
      '--body', 'Check the screen', '--design-project', project, '--design-board', 'web',
      '--design-label', name, '--option', 'Approve=approve', '--allow-custom');
    assert.equal(result.type, 'prompt.ask.ok');
    const row = prompt('list', '--limit', '2000').questions.find(q => q.question_id === id);
    assert.equal(row.state, 'open');
    assert.equal(row.envelope.card.design.revision_id, ids[name]);
    // Only the delivered notification gets the daemon's selection check.
    assert.equal(result.notification.question.card.design.current, true, 'daemon sees fixture selection');
    check('ask ' + name, expected);
    return id;
  };
  await publish('P', 'P');
  await publish('Q', 'P Q');
  await publish('R1', 'P Q R1');
  const first = ask('R1', 'P Q R1');
  assert.equal(prompt('answer', first, '--text', 'Revise the screen').type, 'prompt.answer.ok');
  check('feedback', 'P Q R1');
  await publish('R2', 'P Q R1 R2');
  const second = ask('R2', 'P Q R1 R2');
  await publish('R3', 'P Q R1 R2 R3');
  await publish('R4', 'P Q R1 R2 R3 R4');
  await publish('R5', 'Q R1 R2 R3 R4 R5');
  assert.equal(prompt('answer', second, '--select', 'approve').type, 'prompt.answer.ok');
  check('approval', 'Q R1 R2 R3 R4 R5');
  const result = await run(['prune', '--project', project, '--apply', 'yes']);
  assert.equal(result.applied, true);
  check('prune', 'R3 R4 R5');
  console.log(JSON.stringify(steps));
}

if (require.main === module) journey(process.argv[2]).catch(error => { console.error(error.stack); process.exitCode = 1; });
module.exports = { scenario };
