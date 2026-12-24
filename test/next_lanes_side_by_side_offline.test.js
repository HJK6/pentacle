'use strict';

// The side-by-side picture journey without Chrome: the real entry in jsdom, the gate's lane bridge and the shared
// fixture, walking every screen the packet pictures. Geometry is not measured here; the served run measures it.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const { createRequire } = require('node:module');
const test = require('node:test');
const { JSDOM } = require('jsdom');
const core = require('../pentacle-chat-core/src/services/workLanes.ts');
const { CdpSession } = require('./e2e/lib/cdp');
const { installLaneBridge } = require('./e2e/lib/next_lanes_harness');
const { sideBySideJourney } = require('./e2e/lib/next_lanes_scenarios');
const S = require('./e2e/lib/next_lanes_side_by_side');

test('the side-by-side journey reaches every pictured screen on the shared fixture', async t => {
  const dom = new JSDOM('<main id="app"></main>', { url: 'https://fixture.invalid/next/', runScripts: 'outside-only' });
  t.after(() => dom.window.close());
  const { window } = dom;
  window.fetch = async () => { throw new Error('Unexpected network in the offline side-by-side run'); };
  window.innerWidth = 1440;
  window.requestAnimationFrame = callback => setImmediate(() => callback(window.performance.now()));
  window.matchMedia = query => ({ matches: /reduce/.test(query), media: query, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {} });
  window.PentacleChatCore = core;
  window.PentacleChatStore = { getState: () => ({ sessions: [] }), getLimits: () => [], applyFrame() {}, subscribe() {} };
  window.cc = {
    getChatStreamState: async () => ({ connected: true, sessions: [], notifications: [] }),
    promptList: async () => ({ ok: true, questions: [] }),
    onChatStreamFrame(callback) { window.__nextLanesFrameSink = callback; },
    onPtyData() {},
  };
  window.HTMLElement.prototype.scrollIntoView = () => {};
  const shots = [];
  const checks = [];
  const session = {
    eval: async expression => structuredClone(await window.eval(expression)),
    click: CdpSession.prototype.click,
    waitFor: CdpSession.prototype.waitFor,
    screenshot: async file => { shots.push(file.split('/').pop()); },
  };
  const report = { dir: '/offline', ok(label, passed, detail) { checks.push(label); if (!passed) assert.fail(label + '\n' + JSON.stringify(detail)); } };
  const ctx = { session, report, timeoutMs: 4000 };

  const entry = require.resolve('../renderer/next/entry');
  const entryRequire = createRequire(entry);
  window.Function('require', fs.readFileSync(entry, 'utf8'))(id => {
    if (id === '../web_cc') return { installWebCc() {} };
    if (id.startsWith('@xterm/')) return {};
    return entryRequire(id);
  });
  const fixture = S.shiftStamps(S.sideBySideFixture(), Date.now());
  await installLaneBridge(ctx, { frame: fixture.frame, versions: fixture.versions });
  // The gate's daemon confirms the feed in its snapshot; here the snapshot is sent by hand.
  window.__nextLanesFrameSink({ type: 'snapshot', connected: true, state_version: 1, capabilities: { work_lane_updates_v1: true } });
  window.document.querySelector('[aria-label="Atlas"]')?.click();
  await sideBySideJourney(ctx, fixture);

  const names = ['1-home', '2-inner-open', '3-inner-switched', '4-outer-open', '5-lane', '6-goal', '7-item', '8-updates'];
  assert.deepEqual(shots, ['dark', 'light'].flatMap(theme => names.map(name => `side-by-side-${theme}-${name}.png`)));
  // Closed and each of the four projects open, in two themes.
  assert.equal(checks.filter(label => /no drawn outer name overlaps/.test(label)).length, 10);
});

test('the served overlap check counts a project name over any label and an outer label over an inner one, not labels of one ring', () => {
  const at = (left, top) => ({ left, top, right: left + 40, bottom: top + 14 });
  const labels = [
    { ring: 'in', text: 'Inner a', r: at(0, 0) }, { ring: 'in', text: 'Inner b', r: at(20, 0) },
    { ring: 'out', text: 'Outer a', r: at(100, 100) }, { ring: 'out', text: 'Outer b', r: at(120, 100) },
    { ring: 'name', text: 'Project', r: at(110, 105) }, { ring: 'out', text: 'Outer c', r: at(10, 5) },
  ];
  assert.deepEqual(S.mapLabelOverlaps(labels), [
    ['in:Inner a', 'out:Outer c'], ['in:Inner b', 'out:Outer c'], ['out:Outer a', 'name:Project'], ['out:Outer b', 'name:Project'],
  ]);
});
