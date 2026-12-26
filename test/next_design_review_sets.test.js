'use strict';

// Design reviews open as sets, sections on a phone (spec_pentacle__design_fast_reviews_and_sections_2026_12):
// U2 the set, U4 the In review row, U5 sections, U6 the answer bar.

const assert = require('node:assert/strict');
const test = require('node:test');
const { JSDOM } = require('jsdom');
const { fakeDictation, setHidden } = require('./helpers/fake_microphone');
const { createDesignViewer } = require('../renderer/next/design_viewer');
const { createQuestions } = require('../renderer/next/questions');

const flush = async (n = 6) => { for (let i = 0; i < n; i += 1) await new Promise(resolve => setImmediate(resolve)); };
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
const RECEIPT = 60;
const SHA = n => String(n).repeat(64).slice(0, 64);

// A board of `count` screens in `sections` sections of equal size, a note, an arrow inside the first section,
// one across sections, and `loose` screens outside every section. `phone` screens are taller than wide.
function board({ count = 30, sections = 3, loose = 0, phone = false, prototypes = 0, changed_at = '2026-12-17T10:00:00Z' } = {}) {
  const w = phone ? 400 : 1000, h = phone ? 860 : 700;
  const per = Math.ceil(count / Math.max(1, sections));
  const nodes = [];
  for (let s = 0; s < sections; s += 1) nodes.push({ type: 'section', title: 'Part ' + (s + 1), x: s * 6000 - 100, y: -100, w: 5800, h: 20000 });
  for (let i = 0; i < count; i += 1) {
    const s = sections ? Math.floor(i / per) : 0, j = sections ? i % per : i;
    nodes.push({ type: 'screen', view: 's' + i, title: 'Screen ' + i, x: s * 6000 + (j % 4) * (w + 200), y: Math.floor(j / 4) * (h + 200), w, h });
  }
  for (let i = 0; i < loose; i += 1) nodes.push({ type: 'screen', view: 'loose' + i, title: 'Loose ' + i, x: 100000 + i * 1200, y: 0, w, h });
  nodes.push({ type: 'note', text: 'A note', x: 0, y: 30000, w: 600, h: 200 });
  nodes.push({ type: 'arrow', from: 's0', to: 's1', label: 'inside' });
  if (sections > 1) nodes.push({ type: 'arrow', from: 's0', to: 's' + per, label: 'across' });
  const views = nodes.filter(node => node.type === 'screen').map((node, index) => ({
    id: node.view, title: node.title, screenshots: [{ path: 'screenshots/' + node.view + '.png' }],
    ...(index >= count + loose - prototypes ? { variant: 'prototype' } : {}),
  }));
  return { nodes, views, changed_at };
}

function catalog(boards = { big: board() }, revision = 1) {
  const views = Object.values(boards).flatMap(item => item.views);
  return {
    schema: 'design-catalog.v1',
    projects: [{
      id: 'delivery', title: 'Delivery', revision_id: revision === 1 ? SHA('c') : SHA(revision), manifest: { views },
      designs: Object.entries(boards).map(([id, item]) => ({ id, title: id === 'big' ? 'Big board' : 'Board ' + id, changed_at: item.changed_at, nodes: item.nodes })),
    }],
  };
}

function dom(width = 1440) {
  const page = new JSDOM('<!doctype html><html><body><main id="app"></main><div id="card"></div></body></html>', { url: 'http://example.test/next/design' });
  const { window } = page;
  Object.defineProperty(window, 'innerWidth', { configurable: true, get: () => width });
  Object.defineProperties(window.HTMLElement.prototype, {
    clientWidth: { configurable: true, get: () => width },
    clientHeight: { configurable: true, get: () => 800 },
  });
  return window;
}

// The viewer with a catalog queue; `reviews` is the Questions card's side, a fake or the real one.
function viewer(t, { width = 1440, embedded = false, reviews = null, window = dom(width), onNavigate } = {}) {
  const root = window.document.getElementById('app');
  const queue = [], handled = [];
  let retained;
  const fetch = async url => {
    if (url === '/api/designs/delivery/' + SHA('c') && retained) {
      return Response.json({ project_id: retained.id, title: retained.title, revision_id: SHA('c'), complete: true,
        views: retained.manifest.views, designs: retained.designs });
    }
    if (url !== '/api/designs') return Response.json({ document: '<p>Live</p>' });
    return queue.shift() ?? new Response(null, { status: 304 });
  };
  const view = createDesignViewer(root, { fetch, embedded, reviews, onNavigate: target => { handled.push(target); onNavigate?.(target); } });
  t.after(() => { view.close(); });
  const $ = selector => root.querySelector(selector);
  const $$ = selector => [...root.querySelectorAll(selector)];
  return {
    window, root, view, handled, $, $$,
    respond: (body, etag = '1') => {
      retained ??= body.projects?.find(project => project.id === 'delivery');
      queue.push(Response.json(body, { headers: { ETag: '"' + etag + '"' } }));
    },
    // A response as the server sends it, such as a failure.
    raw: response => queue.push(response),
    async open(target, context) { await view.open(target, context); await flush(); },
    shown: () => $$('.design-screen').map(node => node.dataset.view),
    key(value) { return view.handleKey(new window.KeyboardEvent('keydown', { key: value })); },
    pick(view) { root.querySelector(`.design-screen-hit[data-value="${view}"]`).click(); },
  };
}

// A fake Questions side for the viewer alone: a list, a change signal, pictures and question opening.
function fakeReviews(list = []) {
  const listeners = new Set(), opened = [], bars = [];
  return {
    items: list, opened, bars,
    list: () => list,
    subscribe(listener) { listeners.add(listener); listener(); return () => listeners.delete(listener); },
    change(next) { list.splice(0, list.length, ...next); for (const listener of listeners) listener(); },
    // A picture is the card's own blob: its sha stands in for the image here.
    picture(blob, title, className) {
      return Object.assign(globalThis.__doc.createElement('span'), { className, title: blob.sha });
    },
    mountBar(host, id) {
      const element = host.ownerDocument.createElement('div');
      element.className = 'fake-bar';
      element.dataset.question = id;
      host.append(element);
      const bar = { id, paint() {}, holding: () => false, destroy() { element.remove(); } };
      bars.push(id);
      return bar;
    },
    openQuestion: id => opened.push(id),
  };
}

function review(id, ids, extra = {}) {
  return {
    id, title: 'Review ' + id, created_at: '2026-12-17T09:00:00Z', project_id: 'delivery', design_id: 'big',
    screens: ids.map(view => ({ view_id: view, title: view, blob: { sha: SHA(1), mime: 'image/png' }, w: 1000, h: 700 })), ...extra,
  };
}

const big = { project_id: 'delivery', design_id: 'big' };

// ---------------------------------------------------------------- U2: a set opens as its own screens
test('a set mounts exactly its screens in its order, and no section, arrow or note; the pager counts it', async t => {
  const ui = viewer(t);
  ui.respond(catalog());
  await ui.open({ ...big, view_ids: ['s3', 's1', 's7'] });
  assert.deepEqual(ui.shown(), ['s3', 's1', 's7']);
  assert.equal(ui.$$('.design-section').length, 0);
  assert.equal(ui.$$('.design-note').length, 0);
  assert.equal(ui.$$('.design-arrows g path').length, 0);
  assert.equal(ui.$('button[aria-label="Screens"]').textContent, '3 screens');
  ui.$('button[aria-label="Screens"]').click();
  assert.deepEqual(ui.$$('.design-outline button').map(button => button.dataset.value), ['s3', 's1', 's7']);
  assert.deepEqual(ui.handled.at(-1), { ...big, view_ids: ['s3', 's1', 's7'] });
});

test('an id that is not a screen of the board is skipped; with none left the board opens without the set', async t => {
  const ui = viewer(t);
  ui.respond(catalog());
  await ui.open({ ...big, view_ids: ['s2', 'gone', 's4'] });
  assert.deepEqual(ui.shown(), ['s2', 's4']);
  assert.equal(ui.$('.design-set-count').textContent, '2 of 30 screens');
  assert.deepEqual(ui.handled.at(-1).view_ids, ['s2', 'gone', 's4'], 'the address keeps the set it was given');
  ui.respond(catalog());
  await ui.open({ ...big, view_ids: ['gone'] });
  assert.equal(ui.shown().length, 30);
  assert.equal(ui.$$('.design-section').length, 3);
  assert.deepEqual(ui.handled.at(-1), big);
  assert.equal(ui.$('.design-set-count').hidden, true);
});

test('a set of one screen opens with it current and Escape returns Home', async t => {
  const ui = viewer(t);
  ui.respond(catalog());
  await ui.open({ ...big, view_ids: ['s5'] });
  assert.deepEqual(ui.shown(), ['s5']);
  assert.equal(ui.$('.design-step').hidden, true);
  assert.equal(ui.$('.design-set-count').textContent, '1 of 30 screens');
  assert.ok(ui.$('.design-screen[data-view="s5"]').classList.contains('is-current'));
  assert.equal(ui.key('Escape'), true);
  assert.equal(ui.$('.design-home').hidden, false);
  assert.equal(ui.handled.at(-1), null);
});

test('rows of four web screens or six phone screens, by the first; on the phone layout web stacks and phone goes two a row', async t => {
  const left = (ui, view) => Number.parseFloat(ui.$(`.design-screen[data-view="${view}"]`).style.left);
  const top = (ui, view) => Number.parseFloat(ui.$(`.design-screen[data-view="${view}"]`).style.top);
  const web = board({ count: 8, sections: 0 }), tall = board({ count: 8, sections: 0, phone: true });
  for (const node of tall.nodes) if (node.view) { node.view = 'p' + node.view; }
  for (const view of tall.views) view.id = 'p' + view.id;
  const mixed = catalog({ big: { ...web, nodes: [...web.nodes, ...tall.nodes.filter(node => node.type === 'screen')], views: [...web.views, ...tall.views] } });
  const desk = viewer(t);
  desk.respond(mixed);
  await desk.open({ ...big, view_ids: ['s0', 's1', 's2', 's3', 's4'] });
  assert.equal(top(desk, 's3'), 0);
  assert.ok(top(desk, 's4') > 0, 'the fifth web screen starts a row');
  assert.equal(left(desk, 's4'), 0);
  desk.respond(mixed);
  await desk.open({ ...big, view_ids: ['ps0', 's0', 'ps1', 'ps2', 'ps3', 'ps4', 'ps5'] });
  assert.equal(top(desk, 'ps4'), 0, 'a set led by a phone screen has six a row, a web screen among them');
  assert.ok(top(desk, 'ps5') > 0);

  const phone = viewer(t, { width: 390 });
  phone.respond(mixed);
  await phone.open({ ...big, view_ids: ['s0', 's1'] });
  assert.equal(left(phone, 's1'), 0);
  assert.ok(top(phone, 's1') > 0, 'web screens stack on the phone layout');
  phone.respond(mixed);
  await phone.open({ ...big, view_ids: ['ps0', 'ps1', 'ps2'] });
  assert.equal(top(phone, 'ps1'), 0);
  assert.ok(top(phone, 'ps2') > 0, 'phone screens go two a row');
});

test('the bar: count and Whole board outside the phone layout, a floating pill on it, the crumb only for a known review', async t => {
  const fake = fakeReviews([review('q1', ['s1', 's2'])]);
  const desk = viewer(t, { reviews: fake });
  globalThis.__doc = desk.window.document;
  desk.respond(catalog());
  await desk.open({ ...big, view_ids: ['s1', 's2'] });
  assert.equal(desk.$('.design-board-title').textContent, 'Review q1');
  assert.equal(desk.$('.design-project-crumb').textContent, 'In review');
  assert.equal(desk.$('.design-project-crumb').hidden, false);
  assert.equal(desk.$('.design-set-count').textContent, '2 of 30 screens');
  assert.equal(desk.$('.design-whole').hidden, false);
  assert.equal(desk.$('.design-set-pill').hidden, true);
  desk.respond(catalog());
  await desk.open({ ...big, view_ids: ['s1', 's3'] });
  assert.equal(desk.$('.design-board-title').textContent, 'Big board', 'no review is known: the board names the set');
  assert.equal(desk.$('.design-project-crumb').hidden, true);
  desk.$('.design-project-crumb').hidden = false;

  const phone = viewer(t, { width: 390, reviews: fake });
  phone.respond(catalog());
  await phone.open({ ...big, view_ids: ['s1', 's2'] });
  assert.equal(phone.$('.design-board-title').textContent, 'Review q1');
  assert.equal(phone.$('.design-set-count').hidden, true);
  assert.equal(phone.$('.design-whole').hidden, true);
  assert.equal(phone.$('.design-set-pill').hidden, false);
  assert.match(phone.$('.design-set-pill').textContent, /^2 of 30 screensWhole board$/);
  // "In review" is not drawn on the phone layout: its crumb is hidden there by the stylesheet.
  assert.equal(phone.$('.design-project-crumb').classList.contains('is-kept'), false);
});

test('Back and Escape: a current screen steps back to the overview, the overview returns Home', async t => {
  const ui = viewer(t);
  ui.respond(catalog());
  await ui.open({ ...big, view_id: 's2', view_ids: ['s1', 's2', 's3'] });
  assert.ok(ui.$('.design-screen[data-view="s2"]').classList.contains('is-current'));
  assert.deepEqual(ui.handled.at(-1), { ...big, view_id: 's2', view_ids: ['s1', 's2', 's3'] });
  ui.key('Escape');
  assert.equal(ui.$$('.design-screen.is-current').length, 0);
  assert.deepEqual(ui.handled.at(-1), { ...big, view_ids: ['s1', 's2', 's3'] });
  ui.key('Escape');
  assert.equal(ui.$('.design-home').hidden, false);
  ui.respond(catalog());
  await ui.open({ ...big, view_ids: ['s1', 's2'] });
  ui.$('.design-board-bar [aria-label="Back"]').click();
  assert.equal(ui.$('.design-home').hidden, false);
  assert.equal(ui.handled.at(-1), null);
});

test('stepping keeps the set in the target; Whole board keeps the current screen and drops the set', async t => {
  const ui = viewer(t);
  ui.respond(catalog());
  await ui.open({ ...big, view_ids: ['s1', 's9', 's4'] });
  ui.pick('s9');
  assert.deepEqual(ui.handled.at(-1), { ...big, view_id: 's9', view_ids: ['s1', 's9', 's4'] });
  ui.$('button[aria-label="Next screen"]').click();
  assert.deepEqual(ui.handled.at(-1), { ...big, view_id: 's4', view_ids: ['s1', 's9', 's4'] });
  ui.$('.design-whole').click();
  await flush();
  assert.equal(ui.shown().length, 30);
  assert.ok(ui.$('.design-screen[data-view="s4"]').classList.contains('is-current'));
  assert.deepEqual(ui.handled.at(-1), { ...big, view_id: 's4' });
  assert.equal(ui.$('.design-set-count').hidden, true);
});

test('Whole board on the phone layout opens the canvas of a board over 24 screens, not its sections', async t => {
  const ui = viewer(t, { width: 390 });
  ui.respond(catalog());
  await ui.open({ ...big, view_ids: ['s1', 's2'] });
  ui.$('.design-set-pill button').click();
  await flush();
  assert.equal(ui.$('.design-sections').hidden, true);
  assert.equal(ui.$('.design-board').hidden, false);
  assert.equal(ui.shown().length, 30);
});

test('Show on a new version keeps the set', async t => {
  const ui = viewer(t);
  ui.respond(catalog());
  await ui.open({ ...big, view_ids: ['s1', 's2'] });
  const next = catalog({ big: board({ changed_at: '2026-12-17T11:00:00Z' }) }, 2);
  ui.respond(next, '2');
  await ui.view.refresh();
  assert.equal(ui.$('.design-update').hidden, false);
  ui.$('[aria-label="Show new version"]').click();
  await flush();
  assert.deepEqual(ui.shown(), ['s1', 's2']);
  assert.deepEqual(ui.handled.at(-1).view_ids, ['s1', 's2']);
});

// ---------------------------------------------------------------- U4: Home starts with what is in review
test('the In review row: above Recent, newest first, with the card pictures, count, dot, title, board and age', async t => {
  const now = Date.now(), at = minutes => new Date(now - minutes * 60000).toISOString();
  const phoneShot = view => ({ view_id: view, title: view, blob: { sha: SHA(view.length), mime: 'image/png' }, w: 400, h: 860 });
  const fake = fakeReviews([
    review('old', ['s1', 's2'], { created_at: at(120) }),
    { ...review('tall', [], { created_at: at(5) }), screens: ['s3', 's4', 's5', 's6'].map(phoneShot) },
    review('gone-board', ['s1'], { design_id: 'missing', created_at: at(1) }),
  ]);
  const ui = viewer(t, { reviews: fake });
  globalThis.__doc = ui.window.document;
  ui.respond(catalog());
  await ui.open();
  assert.deepEqual(ui.$$('.design-project-title').map(h => h.firstChild.textContent), ['In review', 'Recent', 'Projects']);
  assert.equal(ui.$('.design-review-title small').textContent, '2');
  const tiles = ui.$$('.design-review-tile');
  assert.deepEqual(tiles.map(tile => tile.dataset.question), ['tall', 'old'], 'newest first; a board not in the library is left out');
  assert.equal(tiles[0].querySelectorAll('.design-tile-still').length, 3, 'three pictures for phone screens');
  assert.equal(tiles[1].querySelectorAll('.design-tile-still').length, 1);
  assert.equal(tiles[1].querySelector('.design-tile-still').title, SHA(1), "the card's own picture");
  assert.equal(tiles[0].querySelector('.design-review-count').textContent, '4');
  assert.ok(tiles[0].querySelector('.design-asks'));
  assert.equal(tiles[0].querySelector('.design-tile-name').textContent, 'Review tall');
  assert.equal(tiles[0].querySelector('.design-tile-meta').textContent, 'Big board · 5m ago');
});

test('with a project filter the row holds its reviews and the grid is headed Boards; with no review there is no row', async t => {
  const fake = fakeReviews([review('q1', ['s1'])]);
  const ui = viewer(t, { reviews: fake });
  globalThis.__doc = ui.window.document;
  ui.respond(catalog({ big: board(), other: board({ count: 2, sections: 0 }) }));
  await ui.open();
  ui.$('.design-filter').click();
  ui.$('.design-pick .dash-project-choice[title="Delivery"]').click();
  assert.deepEqual(ui.$$('.design-project-title').map(h => h.firstChild.textContent), ['In review', 'Boards']);
  fake.change([]);
  assert.deepEqual(ui.$$('.design-project-title').map(h => h.firstChild.textContent), []);
  ui.$('.design-filter').click();
  ui.$('.design-pick .dash-project-choice[title="All projects"]').click();
  assert.deepEqual(ui.$$('.design-project-title').map(h => h.firstChild.textContent), ['Recent', 'Projects']);
  assert.equal(ui.$('.design-review-tile'), null);
});

test('the Design-only page has no row and no bar', async t => {
  const fake = fakeReviews([review('q1', ['s1', 's2'])]);
  const ui = viewer(t, { embedded: true, reviews: fake });
  globalThis.__doc = ui.window.document;
  ui.respond(catalog());
  await ui.open();
  assert.equal(ui.$('.design-review-tile'), null);
  ui.respond(catalog());
  await ui.open({ ...big, view_ids: ['s1', 's2'] });
  assert.equal(ui.$('.design-answer').hidden, true);
  assert.deepEqual(fake.bars, []);
});

test('a tile opens its set with its bar and no Questions card; a tile leaves when its question does; one with no screen left opens its question', async t => {
  const fake = fakeReviews([review('q1', ['s1', 'gone', 's2']), review('q2', ['nope'])]);
  const ui = viewer(t, { reviews: fake });
  globalThis.__doc = ui.window.document;
  ui.respond(catalog());
  await ui.open();
  ui.$('.design-review-tile[data-question="q1"]').click();
  assert.deepEqual(ui.shown(), ['s1', 's2'], 'stale or not, the screens still on the board');
  assert.deepEqual(ui.handled.at(-1), { ...big, view_ids: ['s1', 'gone', 's2'], owner: { id: 'q1', origin: 'tile', ...big, ids: ['s1', 'gone', 's2'] } });
  assert.deepEqual(fake.opened, []);
  assert.equal(ui.$('.design-answer').hidden, false);
  assert.equal(ui.$('.fake-bar').dataset.question, 'q1');
  ui.$('.design-board-bar [aria-label="Back"]').click();
  ui.$('.design-review-tile[data-question="q2"]').click();
  assert.deepEqual(fake.opened, ['q2']);
  assert.equal(ui.$('.design-home').hidden, false);
  fake.change([review('q2', ['nope'])]);
  assert.equal(ui.$('.design-review-tile[data-question="q1"]'), null);
});

// ---------------------------------------------------------------- U5: a large board opens as its sections on a phone
test('sections: the list appears at 25 screens and two sections on the phone layout, and not otherwise', async t => {
  const list = async (boards, target = big, width = 390) => {
    const ui = viewer(t, { width });
    ui.respond(catalog(boards));
    await ui.open(target);
    return ui.$('.design-sections').hidden === false;
  };
  assert.equal(await list({ big: board({ count: 25, sections: 2 }) }), true);
  assert.equal(await list({ big: board({ count: 24, sections: 2 }) }), false);
  assert.equal(await list({ big: board({ count: 30, sections: 1 }) }), false);
  assert.equal(await list({ big: board() }, { ...big, view_id: 's3' }), false);
  assert.equal(await list({ big: board() }, big, 1440), false);
  assert.equal(await list({ big: board({ count: 25, sections: 2, prototypes: 1 }) }), true, 'a prototype counts as a screen');
});

test('sections: one row per section in board order with its pictures and count, none for loose screens, then Whole board', async t => {
  const ui = viewer(t, { width: 390 });
  ui.respond(catalog({ big: board({ count: 30, sections: 3, loose: 2 }) }));
  await ui.open(big);
  const rows = ui.$$('.design-section-row');
  assert.deepEqual(rows.map(row => row.querySelector('b').textContent), ['Part 1', 'Part 2', 'Part 3', 'Whole board']);
  assert.deepEqual(rows.map(row => row.querySelector('small').textContent), ['10 screens', '10 screens', '10 screens', '32 screens']);
  assert.equal(rows[0].querySelectorAll('img').length, 1);
  assert.equal(rows[0].querySelector('img').getAttribute('src'), '/design-media/delivery/' + SHA('c') + '/screenshots/s0.png');
  assert.equal(rows[3].querySelectorAll('img').length, 0);
  assert.equal(ui.$('.design-board-title').textContent, 'Big board');
  assert.deepEqual(ui.handled.at(-1), big);

  const phones = viewer(t, { width: 390 });
  phones.respond(catalog({ big: board({ phone: true }) }));
  await phones.open(big);
  assert.equal(phones.$('.design-section-row').querySelectorAll('img').length, 3, 'three pictures for phone screens');
});

test('a section holds its frame, its screens and the arrows between them, no note; the address stays the board', async t => {
  const ui = viewer(t, { width: 390 });
  ui.respond(catalog());
  await ui.open(big);
  ui.$$('.design-section-row')[0].click();
  await flush();
  assert.equal(ui.$$('.design-section').length, 1);
  assert.deepEqual(ui.shown(), Array.from({ length: 10 }, (_, i) => 's' + i));
  assert.equal(ui.$$('.design-note').length, 0);
  assert.equal(ui.$$('.design-arrows g path').length, 1, 'only the arrow inside the section');
  assert.equal(ui.$('.design-project-crumb').textContent, 'Big board');
  assert.ok(ui.$('.design-project-crumb').classList.contains('is-kept'));
  assert.equal(ui.$('.design-board-title').textContent, 'Part 1');
  ui.pick('s3');
  assert.deepEqual(ui.handled.at(-1), big, 'no screen in the address inside a section');
  ui.key('Escape');
  assert.equal(ui.$$('.design-screen.is-current').length, 0);
  ui.key('Escape');
  assert.equal(ui.$('.design-sections').hidden, false, 'Escape from the overview returns to the list');
  ui.$$('.design-section-row')[1].click();
  ui.$('.design-board-bar [aria-label="Back"]').click();
  assert.equal(ui.$('.design-sections').hidden, false, 'Back in a section returns to the list');
  assert.equal(ui.key('Escape'), true);
  assert.equal(ui.$('.design-home').hidden, false, 'Escape on the list returns Home');
  ui.respond(catalog());
  await ui.open(big);
  ui.$('.design-board-bar [aria-label="Back"]').click();
  assert.equal(ui.$('.design-home').hidden, false, 'Back on the list returns Home');
});

test('Whole board from the list opens everything; Show keeps a section by title or falls back to the list', async t => {
  const ui = viewer(t, { width: 390 });
  ui.respond(catalog());
  await ui.open(big);
  ui.$('.design-section-row.is-whole').click();
  await flush();
  assert.equal(ui.shown().length, 30);
  assert.equal(ui.$$('.design-note').length, 1);

  ui.respond(catalog());
  await ui.open(big);
  ui.$$('.design-section-row')[1].click();
  const renamed = board({ changed_at: '2026-12-17T11:00:00Z' });
  ui.respond(catalog({ big: renamed }, 2), '2');
  await ui.view.refresh();
  ui.$('[aria-label="Show new version"]').click();
  await flush();
  assert.equal(ui.$('.design-board-title').textContent, 'Part 2');
  renamed.nodes[1].title = 'Renamed';
  ui.respond(catalog({ big: { ...renamed, changed_at: '2026-12-17T12:00:00Z' } }, 3), '3');
  await ui.view.refresh();
  ui.$('[aria-label="Show new version"]').click();
  await flush();
  assert.equal(ui.$('.design-sections').hidden, false);
});

// ---------------------------------------------------------------- U6: the answer bar, with the real Questions card
function reviewNotice(id, ids, { created_at = '2026-12-17T09:00:00Z', current = true, design_id = 'big' } = {}) {
  return {
    notification_id: 'notice-' + id, producer: 'agent_question.v1', state: 'open', severity: 'info', created_at,
    title: 'Review ' + id, body: 'Approve these screens.', actions: [{ kind: 'yes_no' }],
    question: {
      question_id: id, producer_stream_id: 'fixture:v2-lead', response_mode: 'single_choice', state: 'open', answer: null,
      snoozed_until: null, allow_custom: true, options: [{ label: 'Approve all ' + ids.length + ' screens', value: 'approve' }],
      card: {
        v: 1, kind: 'review',
        design: {
          project_id: 'delivery', design_id, revision_id: 'c'.repeat(64), label: 'revision 3', current,
          screens: ids.map(view => ({ view_id: view, title: 'Screen ' + view, blob: { sha: SHA(2), mime: 'image/png', bytes: 1 }, w: 1440, h: 900 })),
        },
      },
    },
  };
}

// The workspace page in jsdom: the Questions card beside Design, wired as the entry wires them. What Design
// shows is what it was asked to open until it navigates, then where it navigated, as the entry's slot is.
function workspace(t, notifications, { width = 1440, sessions = [], cc = {}, changed_at, mic, others = {}, receiptMs = RECEIPT, notificationStore, inventory } = {}) {
  const window = dom(width);
  const { document } = window;
  const calls = [], closed = [];
  let control = null, ui = null, shown = null;
  const bridge = {
    open: (target, context) => { shown = target; void ui.open(target, context); },
    showing: () => { const owner = ui.view.owner(); return shown && (owner ? { ...shown, owner } : shown); },
    close: () => { closed.push(Date.now()); shown = null; ui.view.close(); },
  };
  control = createQuestions({
    document, notifications, receiptMs, storage: null, sessions, design: bridge, notificationStore, ...(inventory ? { inventory } : {}),
    dictation: mic ?? { supported: () => false, cancel: async () => {} },
    cc: { notificationResolve: async (...args) => { calls.push(args); return { ok: true }; }, chatFetchBlob: async () => ({ ok: true, content_b64: 'AAAA' }), ...cc },
  });
  control.mountCard(document.getElementById('card'), {});
  const reviews = {
    list: () => control.designReviews(),
    subscribe: listener => control.subscribe(() => listener()),
    picture: (blob, title, className) => control.picture(blob, title, className),
    mountBar: (host, id, handlers) => control.mountDesignAnswer(host, id, handlers),
    openQuestion: id => control.showQuestion(id),
  };
  ui = viewer(t, { window, reviews, onNavigate: target => { shown = target && { ...target }; if (shown) delete shown.owner; } });
  t.after(() => control.dispose());
  // The board last changed before the reviews were asked, unless a test says otherwise.
  const boards = { big: board({ changed_at: changed_at ?? '2026-12-17T08:00:00Z' }), ...others };
  const respond = () => ui.respond(catalog(boards));
  const card = selector => document.getElementById('card').querySelector(selector);
  const type = (element, value) => { element.value = value; element.dispatchEvent(new window.Event('input', { bubbles: true })); };
  return { window, document, control, ui, calls, closed, bridge, respond, card, type, bar: selector => ui.root.querySelector('.design-answer ' + selector) };
}

test('the bar shows for a set opened from the card, from a tile, and from an address matching exactly one open review', async t => {
  const w = workspace(t, [reviewNotice('q1', ['s1', 's2'])]);
  w.card('.nq-row[data-question-id="q1"]').click();
  w.respond();
  w.card('.nq-shot').click();
  await flush(12);
  assert.deepEqual(w.ui.shown(), ['s1', 's2']);
  assert.equal(w.ui.$('.design-answer').hidden, false);
  assert.equal(w.bar('.design-answer-line').textContent, 'Review · revision 3');

  const tile = workspace(t, [reviewNotice('q1', ['s1', 's2'])]);
  tile.respond();
  await tile.ui.open();
  tile.ui.$('.design-review-tile').click();
  await flush(12);
  assert.equal(tile.ui.$('.design-answer').hidden, false);
  assert.equal(tile.card('.nq-review'), null, 'no question card is opened');

  const address = workspace(t, [reviewNotice('q1', ['s1', 's2'])]);
  address.respond();
  await address.ui.open({ ...big, view_ids: ['s1', 's2'] });
  assert.equal(address.ui.$('.design-answer').hidden, false);
  assert.equal(address.ui.$('.design-project-crumb').textContent, 'In review');
});

test('a saved review cannot approve while its current catalog read is outstanding', async t => {
  const w = workspace(t, [reviewNotice('q-test', ['s1', 's2'])]);
  w.respond();
  await w.ui.open();
  let release;
  w.ui.raw(new Promise(resolve => { release = resolve; }));
  const pinned = { ...big, revision_id: SHA('c'), view_id: 's2', view_ids: ['s1', 's2'] };
  const opening = w.ui.view.open(pinned);
  await flush(12);
  const approve = w.bar('.design-answer-approve');
  assert.ok(approve, 'the saved review is already shown');
  const disabled = approve.disabled;
  approve.click();
  approve.dispatchEvent(new w.window.MouseEvent('click', { bubbles: true }));
  await flush();
  const earlyCalls = w.calls.length;
  release(Response.json(catalog({ big: board({ changed_at: '2026-12-17T10:00:00Z' }) }, 2)));
  await opening;
  assert.equal(earlyCalls, 0, 'no approval while the newer listing is still outstanding');
  assert.equal(disabled, true);
  assert.equal(w.bar('.design-answer-approve').hidden, true);
  assert.equal(w.bar('.design-answer-open').hidden, false);
});

test('an old review tile offers Show when the known current catalog returns 304', async t => {
  const w = workspace(t, [reviewNotice('q-test', ['s1', 's2'])]);
  w.ui.respond(catalog({ big: board() }, 2), '2');
  await w.ui.open();
  w.ui.raw(new Response(null, { status: 304 }));
  w.ui.$('.design-review-tile').click();
  await flush(12);
  assert.equal(w.ui.handled.at(-1).revision_id, SHA('c'));
  assert.equal(w.ui.$('.design-update').hidden, false);
});

test('no bar for two matching reviews, a set off by one id or in order, no open review, Whole board, a section or a board', async t => {
  const absent = async (notifications, target, width = 1440) => {
    const w = workspace(t, notifications, { width });
    w.respond();
    await w.ui.open(target);
    return w;
  };
  const two = await absent([reviewNotice('q1', ['s1', 's2']), reviewNotice('q2', ['s1', 's2'])], { ...big, view_ids: ['s1', 's2'] });
  assert.equal(two.ui.$('.design-answer').hidden, true);
  assert.equal(two.ui.$('.design-project-crumb').hidden, true);
  assert.equal((await absent([reviewNotice('q1', ['s1', 's2'])], { ...big, view_ids: ['s1', 's3'] })).ui.$('.design-answer').hidden, true);
  assert.equal((await absent([reviewNotice('q1', ['s1', 's2'])], { ...big, view_ids: ['s2', 's1'] })).ui.$('.design-answer').hidden, true);
  assert.equal((await absent([reviewNotice('q1', ['s1', 's2'])], { ...big, view_ids: ['s1', 's2', 's3'] })).ui.$('.design-answer').hidden, true);
  assert.equal((await absent([], { ...big, view_ids: ['s1', 's2'] })).ui.$('.design-answer').hidden, true);
  assert.equal((await absent([reviewNotice('q1', ['s1', 's2'])], big)).ui.$('.design-answer').hidden, true);
  const whole = await absent([reviewNotice('q1', ['s1', 's2'])], { ...big, view_ids: ['s1', 's2'] });
  whole.ui.$('.design-whole').click();
  await flush();
  assert.equal(whole.ui.$('.design-answer').hidden, true);
  const section = await absent([reviewNotice('q1', ['s1', 's2'])], big, 390);
  section.ui.$$('.design-section-row')[0].click();
  assert.equal(section.ui.$('.design-answer').hidden, true);
});

test('the line names the source the card shows, and approval and feedback send exactly what the card sends', async t => {
  const sessions = [{ stream_id: 'fixture:v2-lead', display_name: 'Pentacle web', visibility: 'default' }];
  const w = workspace(t, [reviewNotice('q1', ['s1', 's2']), reviewNotice('q2', ['s1', 's2', 's3']), reviewNotice('q3', ['s4']), reviewNotice('q4', ['s5'])], { sessions });
  w.respond();
  await w.ui.open({ ...big, view_ids: ['s1', 's2', 's3'] });
  assert.equal(w.bar('.design-answer-line').textContent, 'Pentacle web asks · revision 3');
  assert.equal(w.bar('.design-answer-approve').textContent, 'Approve all 3 screens');
  w.bar('.design-answer-approve').click();
  await flush();
  // The same answer on the card for an identical question.
  w.card('.nq-row[data-question-id="q1"]').click();
  w.card('.nq-approve').click();
  await flush();
  assert.deepEqual(w.calls.map(call => call.slice(1)), [['yes_no', { selections: ['approve'], submit: true }], ['yes_no', { selections: ['approve'], submit: true }]]);
  assert.deepEqual(w.calls.map(call => call[0]), ['notice-q2', 'notice-q1']);

  w.respond();
  await w.ui.open({ ...big, view_ids: ['s4'] });
  w.bar('.design-answer-rest .design-answer-button').click();
  w.type(w.bar('.design-answer-text'), '  Move the filter  ');
  w.bar('.design-answer-send').click();
  await flush();
  w.control.showQuestion('q4');
  w.card('.nq-footer-main .nq-secondary').click();
  w.type(w.card('.nq-feedback-text'), '  Move the filter  ');
  w.card('.nq-feedback-send').click();
  await flush();
  assert.deepEqual(w.calls.slice(2).map(call => call.slice(1)), [['yes_no', { custom_text: 'Move the filter', submit: true }], ['yes_no', { custom_text: 'Move the filter', submit: true }]]);
});

test('a choice with a feedback draft stays feedback in Design and on the question', async t => {
  const w = workspace(t, [reviewNotice('q1', ['s1', 's2'])]);
  w.card('.nq-row[data-question-id="q1"]').click();
  w.respond();
  await w.ui.open({ ...big, view_ids: ['s1', 's2'] });
  w.bar('.design-answer-rest .design-answer-button').click();
  w.bar('.design-answer-write .next-question-option').click();
  assert.equal(w.bar('.design-answer-send').disabled, true);
  assert.equal(w.card('.nq-feedback .next-question-option').getAttribute('aria-checked'), 'true');
  w.type(w.card('.nq-feedback-text'), 'after one revision');
  w.bar('.design-answer-send').click();
  await flush();
  assert.deepEqual(w.calls.map(call => call[2]), [{ selections: ['approve'], custom_text: 'after one revision', submit: true }]);
  assert.equal(w.bar('.design-answer-receipt b').textContent, 'Feedback sent');
});

test('feedback: Send waits for text; Cancel and Escape keep it; the draft is shared with the card both ways; the card Cancel empties it', async t => {
  const w = workspace(t, [reviewNotice('q1', ['s1', 's2'])]);
  w.card('.nq-row[data-question-id="q1"]').click();
  w.respond();
  await w.ui.open({ ...big, view_ids: ['s1', 's2'] });
  w.bar('.design-answer-rest .design-answer-button').click();
  assert.equal(w.bar('.design-answer-bar').dataset.view, 'write');
  assert.equal(w.bar('.design-answer-send').disabled, true);
  w.type(w.bar('.design-answer-text'), 'Lead with the incumbent');
  assert.equal(w.bar('.design-answer-send').disabled, false);
  assert.equal(w.card('.nq-feedback-text').value, 'Lead with the incumbent', 'the card shows the same words');
  w.type(w.card('.nq-feedback-text'), 'Lead with the incumbent price');
  assert.equal(w.bar('.design-answer-text').value, 'Lead with the incumbent price', 'and the bar shows the card\'s');
  [...w.ui.root.querySelectorAll('.design-answer-foot button')].find(button => button.textContent === 'Cancel').click();
  assert.equal(w.bar('.design-answer-bar').dataset.view, 'rest');
  w.bar('.design-answer-rest .design-answer-button').click();
  assert.equal(w.bar('.design-answer-text').value, 'Lead with the incumbent price');
  const escape = new w.window.KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true });
  let reached = false;
  w.document.addEventListener('keydown', () => { reached = true; });
  w.bar('.design-answer-text').dispatchEvent(escape);
  assert.equal(w.bar('.design-answer-bar').dataset.view, 'rest');
  assert.equal(reached, false, 'Escape in the box does nothing else');
  assert.equal(w.ui.$('.design-board').hidden, false);
  w.bar('.design-answer-rest .design-answer-button').click();
  w.card('.nq-feedback-cancel').click();
  await flush();
  assert.equal(w.bar('.design-answer-text').value, '', 'the card\'s Cancel discards the text, and the bar shows the box empty');
  assert.equal(w.calls.length, 0);
});

test('a set opened from a tile or an address: the receipt, then Home without the tile', async t => {
  const sessions = [{ stream_id: 'fixture:v2-lead', display_name: 'Pentacle web', visibility: 'default' }];
  const w = workspace(t, [reviewNotice('q1', ['s1', 's2'])], { sessions });
  w.respond();
  await w.ui.open();
  w.ui.$('.design-review-tile').click();
  await flush(12);
  w.bar('.design-answer-approve').click();
  await flush();
  assert.equal(w.bar('.design-answer-bar').dataset.view, 'receipt');
  assert.equal(w.bar('.design-answer-receipt').textContent, 'ApprovedPentacle web has been told.');
  assert.equal(w.ui.$('.design-board').hidden, false);
  await sleep(RECEIPT + 30);
  await flush();
  assert.equal(w.ui.$('.design-home').hidden, false, 'Home after the receipt');
  assert.equal(w.ui.$('.design-review-tile'), null);
  assert.equal(w.closed.length, 0);

  const plain = workspace(t, [reviewNotice('q1', ['s1', 's2'])]);
  plain.respond();
  await plain.ui.open({ ...big, view_ids: ['s1', 's2'] });
  plain.bar('.design-answer-rest .design-answer-button').click();
  plain.type(plain.bar('.design-answer-text'), 'Change it');
  plain.bar('.design-answer-send').click();
  await flush();
  assert.equal(plain.bar('.design-answer-receipt').textContent, 'Feedback sent', 'no source, no second line');
  await sleep(RECEIPT + 30);
  await flush();
  assert.equal(plain.ui.$('.design-home').hidden, false);
});

test('a set opened from the card: both receipts, then Design closes and the card moves on; answered on the card it closes at once', async t => {
  const w = workspace(t, [reviewNotice('q1', ['s1', 's2']), reviewNotice('q2', ['s3'])]);
  w.card('.nq-row[data-question-id="q1"]').click();
  w.respond();
  w.card('.nq-shot').click();
  await flush(12);
  w.bar('.design-answer-approve').click();
  await flush();
  assert.equal(w.bar('.design-answer-receipt b').textContent, 'Approved');
  assert.equal(w.card('.next-question-sent-label').textContent, 'Answer sent');
  assert.equal(w.closed.length, 0, 'Design waits for the receipt');
  await sleep(RECEIPT + 30);
  await flush();
  assert.equal(w.closed.length, 1);
  assert.equal(w.card('.next-question-sent-label'), null, 'no second receipt');
  assert.equal(w.card('.nq-page').dataset.questionId, 'q2', 'the card moved on to the next question');

  w.respond();
  w.card('.nq-shot').click();
  await flush(12);
  assert.equal(w.ui.$('.design-answer').hidden, false);
  w.card('.nq-approve').click();
  await flush();
  assert.equal(w.closed.length, 2, 'answered on the card: Design closes with its question');
});

test('the bar leaves when its question is answered elsewhere, and the set stays', async t => {
  const w = workspace(t, [reviewNotice('q1', ['s1', 's2'])]);
  w.respond();
  await w.ui.open({ ...big, view_ids: ['s1', 's2'] });
  assert.equal(w.ui.$('.design-answer').hidden, false);
  w.card('.nq-row[data-question-id="q1"]').click();
  w.card('.nq-approve').click();
  await flush();
  assert.equal(w.ui.$('.design-answer').hidden, true);
  assert.deepEqual(w.ui.shown(), ['s1', 's2']);
  assert.equal(w.ui.$('.design-board-title').textContent, 'Big board');
});

test('Not sent, Checking answer status and Check answer status show in the bar with the card\'s words', async t => {
  let release;
  const w = workspace(t, [reviewNotice('q1', ['s1', 's2'])], {
    cc: {
      notificationResolve: async () => ({ ok: false }),
      promptList: () => new Promise(resolve => { release = resolve; }),
    },
  });
  w.respond();
  await w.ui.open({ ...big, view_ids: ['s1', 's2'] });
  w.bar('.design-answer-approve').click();
  await flush();
  assert.equal(w.bar('.design-answer-bar').dataset.view, 'status');
  assert.equal(w.bar('.design-answer-status span').textContent, 'Checking answer status…');
  release({ ok: true, questions: [{ question_id: 'q1', state: 'open' }] });
  await flush();
  assert.equal(w.bar('.design-answer-bar').dataset.view, 'rest');
  assert.equal(w.bar('.design-answer-not-sent').hidden, false);
  assert.equal(w.bar('.design-answer-not-sent').textContent, 'Not sent');

  const failed = workspace(t, [reviewNotice('q1', ['s1', 's2'])], {
    cc: { notificationResolve: async () => ({ ok: false }), promptList: async () => { throw new Error('offline'); } },
  });
  failed.respond();
  await failed.ui.open({ ...big, view_ids: ['s1', 's2'] });
  failed.bar('.design-answer-approve').click();
  await flush();
  assert.equal(failed.bar('.design-answer-status span').textContent, 'Answer status could not be checked.');
  const check = failed.bar('.design-answer-status button');
  assert.equal(check.textContent, 'Check answer status');
  assert.equal(check.hidden, false);
});

test('the changed board: a later board date, or unknown times with the card flag false; the flag alone changes nothing', async t => {
  const changed = async (options, notice) => {
    const w = workspace(t, [notice], options);
    w.respond();
    await w.ui.open({ ...big, view_ids: ['s1', 's2'] });
    return w;
  };
  const later = await changed({ changed_at: '2026-12-17T10:00:00Z' }, reviewNotice('q1', ['s1', 's2'], { created_at: '2026-12-17T09:00:00Z', current: false }));
  assert.equal(later.bar('.design-answer-line').textContent, 'This board changed after the review was asked.');
  assert.equal(later.bar('.design-answer-approve').hidden, true);
  assert.equal(later.bar('.design-answer-open').hidden, false);
  assert.equal(later.bar('.design-answer-rest .design-answer-button').textContent, 'Give feedback');
  later.bar('.design-answer-open').click();
  assert.equal(later.card('.nq-page').dataset.questionId, 'q1', 'Open question shows it in the Questions card');

  const unknown = await changed({}, reviewNotice('q1', ['s1', 's2'], { created_at: 'not a time', current: false }));
  assert.equal(unknown.bar('.design-answer-approve').hidden, true);
  const flagOnly = await changed({ changed_at: '2026-12-17T08:00:00Z' }, reviewNotice('q1', ['s1', 's2'], { created_at: '2026-12-17T09:00:00Z', current: false }));
  assert.equal(flagOnly.bar('.design-answer-approve').hidden, false);
  assert.equal(flagOnly.bar('.design-answer-line').textContent, 'Review · revision 3');
});

test('the bar sits under the canvas, outside the board that holds the pager and zoom', async t => {
  const w = workspace(t, [reviewNotice('q1', ['s1', 's2'])]);
  w.respond();
  await w.ui.open({ ...big, view_ids: ['s1', 's2'] });
  const answer = w.ui.$('.design-answer'), boardEl = w.ui.$('.design-board');
  assert.equal(answer.previousElementSibling, boardEl);
  assert.ok(boardEl.contains(w.ui.$('.design-step')) && boardEl.contains(w.ui.$('.design-zoom')));
  assert.equal(answer.contains(w.ui.$('.design-step')), false);
});

// ---------------------------------------------------------------- Independent QA, cycle 1: the findings
// A recording fake: it logs start and cancel, and hears nothing.
function fakeMic(log) {
  const take = { start: async () => { log.push('start'); }, cancel: async () => { log.push('cancel'); }, poll: () => ({}) };
  return { ...take, supported: () => true, take: () => take };
}

test('a card step never rebinds another review\'s set: card A, Back, tile B on the same board, Next on A', async t => {
  const w = workspace(t, [reviewNotice('a', ['s1', 's2']), reviewNotice('b', ['s3', 's4'])]);
  w.card('.nq-row[data-question-id="a"]').click();
  w.respond();
  w.card('.nq-shot').click();
  await flush(12);
  assert.deepEqual(w.ui.shown(), ['s1', 's2']);
  w.ui.$('.design-board-bar [aria-label="Back"]').click();
  assert.equal(w.ui.handled.at(-1).revision_id, SHA('c'));
  w.ui.$('.design-board-bar [aria-label="Back"]').click();
  w.ui.$('.design-review-tile[data-question="b"]').click();
  await flush(12);
  assert.equal(w.bar('.design-answer-bar').dataset.questionId, 'b');
  w.respond();
  w.card('.nq-nav-button[aria-label="Next screen"]').click();
  await flush(12);
  assert.deepEqual(w.ui.shown(), ['s3', 's4']);
  assert.equal(w.bar('.design-answer-bar').dataset.questionId, 'b');
  assert.equal(w.ui.$('.design-board-title').textContent, 'Review b');
  w.bar('.design-answer-approve').click();
  await flush();
  assert.deepEqual(w.calls.map(call => call[0]), ['notice-b']);
});

test('a Design opened from the card closes with its question after Whole board, and not after Home', async t => {
  const whole = workspace(t, [reviewNotice('a', ['s1', 's2'])]);
  whole.card('.nq-row[data-question-id="a"]').click();
  whole.respond();
  whole.card('.nq-shot').click();
  await flush(12);
  whole.ui.$('.design-whole').click();
  assert.equal(whole.ui.$('.design-answer').hidden, true, 'no bar off the set');
  assert.equal(whole.bridge.showing().owner.id, 'a', 'the card still owns the board');
  whole.card('.nq-approve').click();
  await flush();
  assert.equal(whole.closed.length, 1);

  const home = workspace(t, [reviewNotice('a', ['s1', 's2'])]);
  home.card('.nq-row[data-question-id="a"]').click();
  home.respond();
  home.card('.nq-shot').click();
  await flush(12);
  home.ui.$('.design-board-bar [aria-label="Back"]').click();
  home.ui.$('.design-board-bar [aria-label="Back"]').click();
  home.card('.nq-approve').click();
  await flush();
  assert.equal(home.closed.length, 0);
});

test('identical screens: tile B stays B\'s when card A steps, and B leaving never hands the set to A', async t => {
  const a = reviewNotice('a', ['s1', 's2']), b = reviewNotice('b', ['s1', 's2']);
  const w = workspace(t, [a, b]);
  w.card('.nq-row[data-question-id="a"]').click();
  w.respond();
  w.card('.nq-shot').click();
  await flush(12);
  w.ui.$('.design-board-bar [aria-label="Back"]').click();
  w.ui.$('.design-board-bar [aria-label="Back"]').click();
  w.ui.$('.design-review-tile[data-question="b"]').click();
  await flush(12);
  assert.equal(w.bar('.design-answer-bar').dataset.questionId, 'b');
  const opened = w.ui.handled.length;
  w.respond();
  w.card('.nq-nav-button[aria-label="Next screen"]').click();
  await flush(12);
  assert.equal(w.ui.handled.length, opened, 'the step leaves Design as it is');
  assert.equal(w.bar('.design-answer-bar').dataset.questionId, 'b');
  assert.equal(w.bridge.showing().owner.origin, 'tile');
  w.control.update({ notifications: [a] });
  await flush();
  assert.equal(w.ui.$('.design-answer').hidden, true, 'B answered elsewhere: no bar, and not A\'s');
  assert.equal(w.ui.$('.design-project-crumb').hidden, true);
  assert.equal(w.calls.length, 0);
});

test('the card owns the Design it opens before the board has loaded: answering then closes it', async t => {
  const w = workspace(t, [reviewNotice('a', ['s1', 's2'])]);
  w.card('.nq-row[data-question-id="a"]').click();
  w.card('.nq-shot').click();
  await flush(12);
  assert.equal(w.ui.$('.design-board').hidden, true, 'the catalog has not answered');
  assert.equal(w.bridge.showing().owner.id, 'a');
  w.card('.nq-approve').click();
  await flush();
  assert.equal(w.closed.length, 1);
});

test('the card that owns Design steps it and keeps owning it', async t => {
  const w = workspace(t, [reviewNotice('a', ['s1', 's2'])]);
  w.card('.nq-row[data-question-id="a"]').click();
  w.respond();
  w.card('.nq-shot').click();
  await flush(12);
  w.respond();
  w.card('.nq-nav-button[aria-label="Next screen"]').click();
  await flush(12);
  assert.deepEqual(w.ui.handled.at(-1), {
    ...big, revision_id: SHA('c'), view_id: 's2', view_ids: ['s1', 's2'], owner: { id: 'a', origin: 'card', ...big, ids: ['s1', 's2'] },
  });
  assert.equal(w.bar('.design-answer-bar').dataset.questionId, 'a');
});

test('Show on a newer board refreshes the bar: a later date stops the approval, and an approval still returns Home', async t => {
  const w = workspace(t, [reviewNotice('a', ['s1', 's2'])]);
  w.respond();
  await w.ui.open({ ...big, view_ids: ['s1', 's2'] });
  w.bar('.design-answer-rest .design-answer-button').click();
  w.type(w.bar('.design-answer-text'), 'Keep this');
  const next = board({ changed_at: '2026-12-17T10:00:00Z' });
  next.nodes.find(node => node.view === 's1').view = 'replacement';
  w.ui.respond(catalog({ big: next }, 2), '2');
  await w.ui.view.refresh();
  w.ui.$('[aria-label="Show new version"]').click();
  await flush();
  assert.deepEqual(w.ui.shown(), ['s2']);
  assert.equal(w.bar('.design-answer-bar').dataset.view, 'write', 'the bar keeps its place and the words');
  assert.equal(w.bar('.design-answer-text').value, 'Keep this');
  [...w.ui.root.querySelectorAll('.design-answer-foot button')].find(button => button.textContent === 'Cancel').click();
  assert.equal(w.bar('.design-answer-line').textContent, 'This board changed after the review was asked.');
  assert.equal(w.bar('.design-answer-approve').hidden, true);
  assert.equal(w.bar('.design-answer-open').hidden, false);

  // A newer board still older than the question: the approval goes, and Home follows the receipt.
  const home = workspace(t, [reviewNotice('a', ['s1', 's2'])]);
  home.respond();
  await home.ui.open({ ...big, view_ids: ['s1', 's2'] });
  home.ui.respond(catalog({ big: board({ changed_at: '2026-12-17T08:30:00Z' }) }, 2), '2');
  await home.ui.view.refresh();
  home.ui.$('[aria-label="Show new version"]').click();
  await flush();
  home.bar('.design-answer-approve').click();
  await flush();
  await sleep(RECEIPT + 30);
  await flush();
  assert.equal(home.ui.$('.design-home').hidden, false);
});

test('hiding the page while the bar records keeps the words in the bar and answers nothing', async t => {
  const voice = fakeDictation();
  const w = workspace(t, [reviewNotice('a', ['s1', 's2'])], { mic: voice });
  voice.watch(w.document);
  w.respond();
  await w.ui.open();
  w.ui.$('.design-review-tile').click();
  await flush(12);
  w.bar('.design-answer-rest .design-answer-button').click();
  w.type(w.bar('.design-answer-text'), 'Typed first');
  w.bar('.design-answer-mic').click(); await flush();
  setHidden(w.document, true); await flush();
  assert.equal(voice.microphone.opened[0].stopped, true);
  voice.say('said aloud'); await flush();
  setHidden(w.document, false); await flush();
  assert.equal(w.bar('.design-answer-text').value, 'Typed first\nsaid aloud');
  assert.equal(w.bar('.nq-voice-panel').hidden, true);
  assert.equal(w.calls.length, 0); assert.equal(voice.listeners(), 0);
});

test('Cancel in the bar ends its recording at once and keeps the typed words', async t => {
  const log = [];
  const w = workspace(t, [reviewNotice('a', ['s1', 's2'])], { mic: fakeMic(log) });
  w.respond();
  await w.ui.open();
  w.ui.$('.design-review-tile').click();
  await flush(12);
  w.bar('.design-answer-rest .design-answer-button').click();
  w.type(w.bar('.design-answer-text'), 'Typed first');
  w.bar('.design-answer-mic').click(); await flush();
  w.bar('.design-answer-foot .design-answer-button').click(); await flush();
  assert.deepEqual(log, ['start', 'cancel']);
  w.bar('.design-answer-rest .design-answer-button').click();
  assert.equal(w.bar('.design-answer-text').value, 'Typed first');
});

test('Back while the bar records: the recording is cancelled and the typed words stay', async t => {
  const log = [];
  const w = workspace(t, [reviewNotice('a', ['s1', 's2'])], { mic: fakeMic(log) });
  w.respond();
  await w.ui.open();
  w.ui.$('.design-review-tile').click();
  await flush(12);
  w.bar('.design-answer-rest .design-answer-button').click();
  w.type(w.bar('.design-answer-text'), 'Typed first');
  w.bar('.design-answer-mic').click();
  await flush();
  assert.equal(w.bar('.nq-voice-panel').hidden, false);
  w.ui.$('.design-board-bar [aria-label="Back"]').click();
  await flush();
  assert.equal(w.ui.$('.design-home').hidden, false);
  assert.deepEqual(log, ['start', 'cancel']);
  w.ui.$('.design-review-tile').click();
  await flush(12);
  w.bar('.design-answer-rest .design-answer-button').click();
  assert.equal(w.bar('.design-answer-text').value, 'Typed first');
  assert.equal(w.bar('.nq-voice-panel').hidden, true);
});

test('the mic is an icon with an accessible name, as on the card', async t => {
  const w = workspace(t, [reviewNotice('a', ['s1', 's2'])], { mic: fakeMic([]) });
  w.respond();
  await w.ui.open({ ...big, view_ids: ['s1', 's2'] });
  w.bar('.design-answer-rest .design-answer-button').click();
  const mic = w.bar('.design-answer-mic');
  assert.equal(mic.textContent, '');
  assert.equal(mic.getAttribute('aria-label'), 'Speak');
  assert.ok(mic.querySelector('svg'));
});

test('two sections of one title: each row opens its own section', async t => {
  const ui = viewer(t, { width: 390 });
  const b = board();
  b.nodes[1].title = b.nodes[0].title;
  ui.respond(catalog({ big: b }));
  await ui.open(big);
  ui.$$('.design-section-row')[1].click();
  await flush();
  assert.equal(ui.shown()[0], 's10');
  assert.equal(ui.$('.design-board-title').textContent, 'Part 1');
});

test('a feedback send that fails shows Not sent beside the box and keeps the words', async t => {
  const w = workspace(t, [reviewNotice('a', ['s1', 's2'])], {
    cc: { notificationResolve: async () => ({ ok: false }), promptList: async () => ({ ok: true, questions: [{ question_id: 'a', state: 'open' }] }) },
  });
  w.respond();
  await w.ui.open({ ...big, view_ids: ['s1', 's2'] });
  w.bar('.design-answer-rest .design-answer-button').click();
  w.type(w.bar('.design-answer-text'), 'Please change');
  w.bar('.design-answer-send').click();
  await flush();
  assert.equal(w.bar('.design-answer-bar').dataset.view, 'write');
  const notSent = w.bar('.design-answer-not-sent');
  assert.equal(!!notSent.closest('[hidden]'), false);
  assert.equal(notSent.hidden, false);
  assert.equal(w.bar('.design-answer-text').value, 'Please change');
});

test('Whole board during the receipt: the bar stays with its set, and Design stays on the board', async t => {
  const w = workspace(t, [reviewNotice('a', ['s1', 's2'])]);
  w.respond();
  await w.ui.open({ ...big, view_ids: ['s1', 's2'] });
  w.bar('.design-answer-approve').click();
  await flush();
  assert.equal(w.bar('.design-answer-bar').dataset.view, 'receipt');
  w.ui.$('.design-whole').click();
  assert.equal(w.ui.shown().length, 30);
  assert.equal(w.ui.$('.design-answer').hidden, true);
  await sleep(RECEIPT + 30);
  await flush();
  assert.equal(w.ui.$('.design-board').hidden, false, 'no Home after a receipt the reader left');
});

test('a set opened from the card on the phone layout: one receipt, then Design closes and the card moves on', async t => {
  const w = workspace(t, [reviewNotice('q1', ['s1', 's2']), reviewNotice('q2', ['s3'])], { width: 390 });
  w.card('.nq-row[data-question-id="q1"]').click();
  w.respond();
  w.card('.nq-shot').click();
  await flush(12);
  assert.equal(w.ui.root.classList.contains('design-phone'), true);
  assert.deepEqual(w.ui.shown(), ['s1', 's2']);
  w.bar('.design-answer-approve').click();
  await flush();
  assert.equal(w.bar('.design-answer-receipt b').textContent, 'Approved');
  assert.equal(w.closed.length, 0);
  await sleep(RECEIPT + 30);
  await flush();
  assert.equal(w.closed.length, 1);
  assert.equal(w.card('.next-question-sent-label'), null, 'no second receipt');
  assert.equal(w.card('.nq-page').dataset.questionId, 'q2');
});

// One table over who opened the set, where the reader went, and where the question was answered: the bar's
// question, whether Design closes, and the bar's receipt. Its receipt is long enough to be seen on a busy host.
const TABLE_RECEIPT = 300;
const ORIGINS = ['card', 'tile', 'address'];
const EXITS = ['stay', 'whole', 'home', 'other tile', 'other board', 'show'];
const SOURCES = ['bar', 'card', 'elsewhere'];
const expectedBar = exit => (exit === 'stay' || exit === 'show' ? 'a' : exit === 'other tile' ? 'b' : undefined);
const expectedClose = (origin, exit) => origin === 'card' && ['stay', 'whole', 'show'].includes(exit);

for (const origin of ORIGINS) {
  for (const exit of EXITS) {
    test(`ownership: opened from ${origin}, ${exit}, answered on the bar, the card or elsewhere`, async t => {
      for (const source of SOURCES) {
        if (source === 'bar' && expectedBar(exit) !== 'a') continue;
        const a = reviewNotice('a', ['s1', 's2']), b = reviewNotice('b', ['s3', 's4']);
        const others = { other: board({ count: 4, sections: 1, changed_at: '2026-12-17T07:00:00Z' }) };
        const w = workspace(t, [a, b], { others, receiptMs: TABLE_RECEIPT });
        const label = `${origin} / ${exit} / ${source}`;
        if (origin === 'card') {
          w.card('.nq-row[data-question-id="a"]').click();
          w.respond();
          w.card('.nq-shot').click();
          await flush(12);
        } else if (origin === 'tile') {
          w.respond();
          await w.ui.open();
          w.ui.$('.design-review-tile[data-question="a"]').click();
          await flush(12);
        } else {
          w.respond();
          await w.ui.open({ ...big, view_ids: ['s1', 's2'] });
        }
        assert.equal(w.bar('.design-answer-bar')?.dataset.questionId, 'a', label + ': opened');
        if (exit === 'whole') w.ui.$('.design-whole').click();
        if (['home', 'other tile', 'other board'].includes(exit)) {
          w.ui.$('.design-board-bar [aria-label="Back"]').click();
          if (origin === 'card') w.ui.$('.design-board-bar [aria-label="Back"]').click();
        }
        if (exit === 'other tile') w.ui.$('.design-review-tile[data-question="b"]').click();
        await flush(12);
        if (exit === 'other board') w.ui.$('.design-tile[aria-label="Board other"]').click();
        if (exit === 'show') {
          w.ui.respond(catalog({ big: board({ changed_at: '2026-12-17T08:30:00Z' }), ...others }, 2), '2');
          await w.ui.view.refresh();
          w.ui.$('[aria-label="Show new version"]').click();
          await flush();
        }
        await flush();
        assert.equal(w.bar('.design-answer-bar')?.dataset.questionId, expectedBar(exit), label + ': bar');
        if (source === 'bar') {
          w.bar('.design-answer-approve').click();
          await flush();
          assert.equal(w.bar('.design-answer-bar').dataset.view, 'receipt', label + ': the bar\'s receipt');
        } else if (source === 'card') {
          w.control.showQuestion('a');
          w.card('.nq-approve').click();
          await flush();
          if (expectedBar(exit) === 'a' && !expectedClose(origin, exit)) assert.equal(w.ui.$('.design-answer').hidden, true, label + ': no bar receipt');
        } else {
          if (origin === 'card') w.control.showQuestion('a');
          w.control.update({ notifications: [b] });
          await flush();
        }
        await sleep(TABLE_RECEIPT + 50);
        await flush();
        assert.equal(w.closed.length, expectedClose(origin, exit) ? 1 : 0, label + ': close');
        assert.deepEqual(w.calls.map(call => call[0]), source === 'elsewhere' ? [] : ['notice-a'], label + ': answered once');
        if (source === 'bar' && origin !== 'card') assert.equal(w.ui.$('.design-home').hidden, false, label + ': Home after the receipt');
        if (exit === 'other tile') assert.equal(w.bar('.design-answer-bar')?.dataset.questionId, 'b', label + ': B keeps its bar');
      }
    });
  }
}

// ---------------------------------------------------------------- The bar from the latest facts, whatever order they arrive in
// The page's question lists, as the entry feeds them: prompt.list (no date, no current flag) and notification.list.
const { createQuestionNotifications } = require('../renderer/next/question_notifications');

function stale(id, { current = false } = {}) {
  const notice = reviewNotice(id, ['s1', 's2'], { current });
  notice.question.spec_id = null;
  return notice;
}

function promptRow(notice) {
  const envelope = structuredClone(notice.question);
  delete envelope.card.design.current;
  return { ...notice.question, notification_id: notice.notification_id, envelope: { ...envelope, title: notice.title, body: notice.body } };
}

async function delivered(t, prompted, { changed_at = '2026-12-17T10:00:00Z', target = { ...big, view_ids: ['s1', 's2'] } } = {}) {
  const w = workspace(t, [], { changed_at });
  const stream = createQuestionNotifications(() => w.control.update({ notifications: stream.values() }), {
    promptList: async () => ({ ok: true, questions: prompted().map(promptRow) }),
  });
  w.respond();
  await w.ui.open(target);
  return { w, stream, approve: () => w.bar('.design-answer-approve') };
}

test('prompt.list then notification.list: the date that arrives second stops the approval of a changed board', async t => {
  const a = stale('a');
  const { w, stream, approve } = await delivered(t, () => [a]);
  const version = stream.readVersion();
  await stream.refreshIdentities();
  await flush();
  assert.equal(approve().hidden, false, 'no date and no flag yet');
  stream.ingest([a], version);
  await flush();
  assert.equal(approve().hidden, true);
  assert.equal(w.bar('.design-answer-open').hidden, false);
  assert.equal(w.bar('.design-answer-line').textContent, 'This board changed after the review was asked.');
});

test('notification.list then prompt.list: the approval of a changed board stays stopped', async t => {
  const a = stale('a');
  const { w, stream, approve } = await delivered(t, () => [a]);
  stream.ingest([a]);
  await flush();
  assert.equal(approve().hidden, true);
  await stream.refreshIdentities();
  await flush();
  assert.equal(approve().hidden, true);
  assert.equal(w.calls.length, 0);
});

test('an address bound on a partial list: a second identical review hides the bar, and the set never passes to it', async t => {
  const a = stale('a', { current: true }), b = stale('b', { current: true });
  let prompted = [a, b];
  const { w, stream } = await delivered(t, () => prompted, { changed_at: '2026-12-17T08:00:00Z' });
  stream.ingest([a]);
  await flush();
  assert.equal(w.bar('.design-answer-bar').dataset.questionId, 'a');
  await stream.refreshIdentities();
  await flush();
  assert.equal(w.control.designReviews().length, 2);
  assert.equal(w.ui.$('.design-answer').hidden, true, 'two matches: no review is known');
  assert.equal(w.ui.$('.design-project-crumb').hidden, true);
  // A leaves: B is now the one match, but the address was A's.
  prompted = [b];
  w.control.update({ notifications: [b] });
  await flush();
  assert.equal(w.ui.$('.design-answer').hidden, true);
  assert.equal(w.bridge.showing().owner.id, 'a');
  assert.equal(w.calls.length, 0);
});

test('an address bound to A: when B leaves again, A is the one match and its bar returns', async t => {
  const a = stale('a', { current: true }), b = stale('b', { current: true });
  const { w, stream } = await delivered(t, () => [a, b], { changed_at: '2026-12-17T08:00:00Z' });
  stream.ingest([a]);
  await flush();
  await stream.refreshIdentities();
  await flush();
  assert.equal(w.ui.$('.design-answer').hidden, true);
  w.control.update({ notifications: [a] });
  await flush();
  assert.equal(w.bar('.design-answer-bar').dataset.questionId, 'a');
});

test('a listing that arrives after the bar draws stops the approval, from an address, a tile or the card', async t => {
  for (const origin of ['address', 'tile', 'card']) {
    const w = workspace(t, [reviewNotice('a', ['s1', 's2'])]);
    if (origin === 'card') {
      w.card('.nq-row[data-question-id="a"]').click();
      w.respond();
      w.card('.nq-shot').click();
      await flush(12);
    } else if (origin === 'tile') {
      w.respond();
      await w.ui.open();
      w.ui.$('.design-review-tile').click();
      await flush(12);
    } else {
      w.respond();
      await w.ui.open({ ...big, view_ids: ['s1', 's2'] });
    }
    assert.equal(w.bar('.design-answer-approve').hidden, false, origin);
    w.ui.respond(catalog({ big: board({ changed_at: '2026-12-17T10:00:00Z' }) }, 2), '2');
    await w.ui.view.refresh();
    assert.equal(w.ui.$('.design-update').hidden, false, origin + ': the newer board waits for Show');
    assert.equal(w.bar('.design-answer-approve').hidden, true, origin);
    assert.equal(w.bar('.design-answer-open').hidden, false, origin);
  }
});

test('the approval is checked again at the click: a board that changed since the bar drew refuses it and keeps the draft', async t => {
  const w = workspace(t, [reviewNotice('a', ['s1', 's2'])]);
  const host = w.document.createElement('div');
  w.document.body.append(host);
  let boardDate = '2026-12-17T08:00:00Z';
  const bar = w.control.mountDesignAnswer(host, 'a', { origin: 'address', changedAt: () => boardDate });
  t.after(() => bar.destroy());
  bar.paint();
  host.querySelector('.design-answer-rest .design-answer-button').click();
  w.type(host.querySelector('.design-answer-text'), 'Keep these words');
  [...host.querySelectorAll('.design-answer-foot button')].find(button => button.textContent === 'Cancel').click();
  const approve = host.querySelector('.design-answer-approve');
  assert.equal(approve.hidden, false);
  boardDate = '2026-12-17T10:00:00Z';
  approve.click();
  await flush();
  assert.equal(w.calls.length, 0, 'nothing is sent');
  assert.equal(approve.hidden, true);
  assert.equal(host.querySelector('.design-answer-open').hidden, false);
  host.querySelector('.design-answer-rest .design-answer-button').click();
  assert.equal(host.querySelector('.design-answer-text').value, 'Keep these words');
});

// ---------------------------------------------------------------- The approval's inputs, one row per cell
// Every input the approval reads (owner, the question's presence, created_at, current, the listing's changed_at,
// the listing's availability, the address's match count), by when it arrives and who opened the set. The page
// is fed as the entry feeds it: one notification store for frames, notification.list, prompt.list and the
// card's re-read. Each row ends with the approval sent, refused (Open question in its place), or no bar. A card
// whose flag reads false at the click opens the board, not the set (item 8), so it has no bar: those cells are
// 'no bar' for the card.
const ASKED = '2026-12-17T09:00:00Z', EARLIER = '2026-12-17T08:00:00Z', LATER = '2026-12-17T10:00:00Z';

function asked(id, { current, at = ASKED } = {}) {
  const notice = reviewNotice(id, ['s1', 's2'], { current: true });
  notice.question.spec_id = null;
  if (current === undefined) delete notice.question.card.design.current; else notice.question.card.design.current = current;
  if (at === null) delete notice.created_at; else notice.created_at = at;
  return notice;
}

async function bench(t, origin, { first = [], prompted = null, board: boardAt = EARLIER, reread } = {}) {
  let w = null;
  const stream = createQuestionNotifications(() => w?.control.update({ notifications: stream.values() }),
    prompted ? { promptList: async () => ({ ok: true, questions: prompted().map(promptRow) }) } : {});
  stream.ingest(first);
  const listed = { big: board({ changed_at: boardAt }) };
  if (boardAt === null) delete listed.big.changed_at;
  w = workspace(t, stream.values(), {
    notificationStore: stream,
    cc: { notificationList: async () => ({ ok: true, notifications: reread ? [reread()] : [] }) },
  });
  const respond = () => w.ui.respond(catalog(listed));
  const b = {
    w, stream,
    deliver: (...notices) => { stream.ingest(notices); return flush(); },
    listing: async (changed_at, { fail = false } = {}) => {
      if (fail) w.ui.raw(new Response(null, { status: 500 }));
      else {
        const next = board({ changed_at });
        if (changed_at === null) delete next.changed_at;
        w.ui.respond(catalog({ big: next }, 2), '2');
      }
      await w.ui.view.refresh();
    },
    async open() {
      if (origin === 'card') {
        w.card('.nq-row[data-question-id="a"]').click();
        respond();
        w.card('.nq-shot').click();
        await flush(12);
      } else if (origin === 'tile') {
        respond();
        await w.ui.open();
        w.ui.$('.design-review-tile[data-question="a"]').click();
        await flush(12);
      } else {
        respond();
        await w.ui.open({ ...big, view_ids: ['s1', 's2'] });
      }
      await flush();
    },
    async outcome() {
      const approve = w.bar('.design-answer-approve');
      if (!approve) return 'no bar';
      if (approve.hidden) return w.bar('.design-answer-open').hidden ? 'hidden' : 'refused';
      approve.click();
      await flush();
      // A click refused at the last moment sends nothing and shows Open question.
      return w.calls.length ? 'sent' : 'refused';
    },
  };
  return b;
}

const MATRIX = [
  // created_at: authoritative with the listing's date when both are readable.
  { input: 'created_at', order: 'readable at draw, board older, flag false', origins: ORIGINS, expect: 'sent',
    run: async b => { await b.open(); } , setup: { first: [asked('a', { current: false })] } },
  { input: 'created_at', order: 'readable at draw, board newer', origins: ORIGINS, expect: 'refused',
    setup: { first: [asked('a', { current: true })], board: LATER }, run: async b => { await b.open(); } },
  { input: 'created_at', order: 'arrives after draw (prompt.list, then notification.list), board newer', origins: ORIGINS, expect: 'refused',
    setup: { prompted: () => [asked('a', { current: true })], board: LATER },
    run: async b => {
      const version = b.stream.readVersion();
      await b.stream.refreshIdentities();
      await b.open();
      b.stream.ingest([asked('a', { current: true })], version);
      await flush();
    } },
  { input: 'created_at', order: 'arrives after draw, board older, flag false', origins: ORIGINS, expect: 'sent',
    setup: { first: [asked('a', { current: false, at: null })] },
    run: async b => { await b.open(); await b.deliver(asked('a', { current: false })); } },
  // current: decides only when a date is unreadable; the newest observation wins, by arrival.
  { input: 'current', order: 'false at draw, no date', origins: ORIGINS, expect: 'refused',
    setup: { first: [asked('a', { current: false, at: null })] }, run: async b => { await b.open(); } },
  { input: 'current', order: 'true at draw, later delivery false, no date', origins: ORIGINS, expect: 'refused',
    setup: { first: [asked('a', { current: true, at: null })] },
    run: async b => { await b.open(); await b.deliver(asked('a', { current: false, at: null })); } },
  { input: 'current', order: 'false at draw, later delivery true, no date', origins: ORIGINS, expect: 'sent',
    setup: { first: [asked('a', { current: false, at: null })] },
    run: async b => { await b.open(); await b.deliver(asked('a', { current: true, at: null })); } },
  { input: 'current', order: 'click re-read true, later delivery false, no date', origins: ['card'], expect: 'refused',
    setup: { first: [asked('a', { current: true, at: null })], reread: () => asked('a', { current: true, at: null }) },
    run: async b => { await b.open(); await b.deliver(asked('a', { current: false, at: null })); } },
  { input: 'current', order: 'delivery false, click re-read true (newest), no date', origins: ['card'], expect: 'sent',
    setup: { first: [asked('a', { current: false, at: null })], reread: () => asked('a', { current: true, at: null }) },
    run: async b => { await b.open(); } },
  { input: 'current', order: 'click re-read false, later delivery true, no date', origins: ['card'], expect: 'sent',
    setup: { first: [asked('a', { current: true, at: null })], reread: () => asked('a', { current: false, at: null }) },
    run: async b => { await b.open(); await b.deliver(asked('a', { current: true, at: null })); } },
  { input: 'current', order: 'readable dates win over a later false flag', origins: ORIGINS, expect: 'sent',
    setup: { first: [asked('a', { current: true })] },
    run: async b => { await b.open(); await b.deliver(asked('a', { current: false })); } },
  // The listing's changed_at and its availability.
  { input: 'listing changed_at', order: 'newer listing arrives after draw', origins: ORIGINS, expect: 'refused',
    setup: { first: [asked('a', { current: true })] }, run: async b => { await b.open(); await b.listing(LATER); } },
  { input: 'listing changed_at', order: 'missing at draw, flag false', origins: ORIGINS, expect: 'refused',
    setup: { first: [asked('a', { current: false })], board: null }, run: async b => { await b.open(); } },
  { input: 'listing changed_at', order: 'missing at draw, flag true', origins: ORIGINS, expect: 'sent',
    setup: { first: [asked('a', { current: true })], board: null }, run: async b => { await b.open(); } },
  { input: 'listing changed_at', order: 'missing in a later listing, flag false', origins: ORIGINS, expect: 'refused',
    setup: { first: [asked('a', { current: false })] }, run: async b => { await b.open(); await b.listing(null); } },
  { input: 'listing changed_at', order: 'missing in a later listing, a later delivery turns the flag false', origins: ORIGINS, expect: 'refused',
    setup: { first: [asked('a', { current: true })] },
    run: async b => { await b.open(); await b.listing(null); await b.deliver(asked('a', { current: false })); } },
  { input: 'listing availability', order: 'a later listing fails: the last one stands', origins: ORIGINS, expect: 'sent',
    setup: { first: [asked('a', { current: true })] }, run: async b => { await b.open(); await b.listing(null, { fail: true }); } },
  { input: 'listing availability', order: 'a later listing fails after a newer one', origins: ORIGINS, expect: 'refused',
    setup: { first: [asked('a', { current: true })] },
    run: async b => { await b.open(); await b.listing(LATER); await b.listing(null, { fail: true }); } },
  // The question's presence.
  { input: 'question presence', order: 'answered elsewhere after draw', origins: ORIGINS, expect: 'no bar',
    setup: { first: [asked('a', { current: true })] },
    run: async b => { await b.open(); await b.deliver({ ...asked('a', { current: true }), state: 'answered' }); } },
  // The address's match count; a card or a tile is bound to its question and the count is no input there.
  { input: 'match count', order: 'a second identical review arrives after draw', origins: ['address'], expect: 'no bar',
    setup: { first: [asked('a', { current: true })] }, run: async b => { await b.open(); await b.deliver(asked('b', { current: true })); } },
  { input: 'match count', order: 'a second identical review arrives after draw', origins: ['card', 'tile'], expect: 'sent',
    setup: { first: [asked('a', { current: true })] }, run: async b => { await b.open(); await b.deliver(asked('b', { current: true })); } },
  { input: 'match count', order: 'none at draw: no owner', origins: ['address'], expect: 'no bar',
    setup: { first: [] }, run: async b => { await b.open(); } },
  { input: 'match count', order: 'two at draw, then the other leaves', origins: ['address'], expect: 'sent',
    setup: { first: [asked('a', { current: true }), asked('b', { current: true })] },
    run: async b => { await b.open(); await b.deliver({ ...asked('b', { current: true }), state: 'answered' }); } },
  { input: 'match count', order: 'owner A, B arrives, A leaves: never B', origins: ['address'], expect: 'no bar',
    setup: { first: [asked('a', { current: true })] },
    run: async b => {
      await b.open();
      await b.deliver(asked('b', { current: true }));
      await b.deliver({ ...asked('a', { current: true }), state: 'answered' });
    } },
];

for (const row of MATRIX) {
  for (const origin of row.origins) {
    test(`approval matrix: ${row.input}, ${row.order}, opened from ${origin}`, async t => {
      const b = await bench(t, origin, row.setup);
      await row.run(b);
      const expect = typeof row.expect === 'string' ? row.expect : row.expect[origin] ?? row.expect.other;
      assert.equal(await b.outcome(), expect);
    });
  }
}

// ---------------------------------------------------------------- Leaving the question: Later elsewhere, and a picture click's read
function withLater(notice) {
  return { ...notice, question: { ...notice.question, snoozed_until: new Date(Date.now() + 3_600_000).toISOString() } };
}

test('sent to Later elsewhere: a Design the card opened closes; a tile\'s or an address\'s set stays', async t => {
  for (const origin of ORIGINS) {
    const a = asked('a', { current: true });
    const b = await bench(t, origin, { first: [a] });
    await b.open();
    assert.equal(b.w.bar('.design-answer-bar').dataset.questionId, 'a', origin);
    await b.deliver(withLater(a));
    assert.equal(b.w.control.getSnapshot().snoozed[0].id, 'a', origin);
    assert.equal(b.w.ui.$('.design-answer').hidden, true, origin);
    assert.equal(b.w.closed.length, origin === 'card' ? 1 : 0, origin);
    if (origin !== 'card') assert.deepEqual(b.w.ui.shown(), ['s1', 's2'], origin);
  }
});

test('a picture click opens nothing when its question is answered, dismissed, sent to Later or left during the read, or clicked again', async t => {
  for (const event of ['answered', 'dismissed', 'later', 'left', 'clicked again']) {
    let w = null;
    const finishes = [];
    const a = asked('a', { current: true });
    const stream = createQuestionNotifications(() => w?.control.update({ notifications: stream.values() }));
    stream.ingest([a, asked('b', { current: true })]);
    w = workspace(t, stream.values(), {
      notificationStore: stream,
      cc: { notificationList: () => new Promise(resolve => finishes.push(() => resolve({ ok: true, notifications: [a] }))) },
    });
    w.control.showQuestion('a');
    w.card('.nq-shot').click();
    if (event === 'left') w.control.showQuestion('b');
    else if (event === 'later') stream.ingest([withLater(a)]);
    else if (event === 'clicked again') w.card('.nq-shot').click();
    else stream.ingest([{ ...a, state: event }]);
    await flush();
    w.respond();
    finishes[0]();
    await flush(16);
    assert.equal(w.ui.view.owner(), null, event + ': the first click opened nothing');
    if (event === 'clicked again') {
      w.respond();
      finishes[1]();
      await flush(16);
      assert.equal(w.ui.view.owner().id, 'a', 'the second click opens Design');
      assert.equal(w.bar('.design-answer-bar').dataset.questionId, 'a');
    }
  }
});

// Where the card is mounted does not matter: the Questions card, a lane, a spec page, or the Later list.
// Only the question's own exits (answered, dismissed, its Later state changing, leaving it) and a newer
// click drop the open; the main card moving to another question leaves only the question it showed.
const MOUNTS = ['main', 'lane', 'spec page', 'Later list'];
const PICK_EXITS = ['none', 'answer', 'dismiss', 'Later mid-read', 'switch card', 'newer click'];
const LANES = { lanes: [{ lane_id: 'lane-a', title: 'Pentacle', members_total: 1, progress: { members: [{ spec_id: 'spec-a', title: 'Spec A' }] } }] };

for (const mount of MOUNTS) {
  test(`a picture click from the ${mount} opens Design unless its question is left during the read`, async t => {
    for (const exit of PICK_EXITS) {
      let w = null;
      const finishes = [];
      const a = asked('a', { current: true }), b = asked('b', { current: true });
      a.question.spec_id = 'spec-a';
      const first = mount === 'Later list' ? withLater(a) : a;
      const stream = createQuestionNotifications(() => w?.control.update({ notifications: stream.values() }));
      stream.ingest([first, b]);
      w = workspace(t, stream.values(), {
        notificationStore: stream, inventory: LANES,
        cc: { notificationList: () => new Promise(resolve => finishes.push(() => resolve({ ok: true, notifications: [first] }))) },
      });
      const embedded = mount === 'lane' || mount === 'spec page';
      let shot = () => w.card('.nq-shot');
      if (embedded) {
        const host = w.document.createElement('div');
        w.document.body.append(host);
        w.control.mountCards(host, mount === 'lane' ? { level: 'lane', laneId: 'lane-a' } : { level: 'spec', specId: 'spec-a', laneId: 'lane-a' });
        shot = () => host.querySelector('.nq-shot');
      } else w.control.showQuestion('a');
      assert.equal(w.control.getSnapshot()[mount === 'Later list' ? 'snoozed' : 'list'].some(item => item.id === 'a'), true, mount);
      assert.equal(shot()?.disabled, false, `${mount}: the picture is enabled`);
      shot().click();
      if (exit === 'answer') stream.ingest([{ ...first, state: 'answered' }]);
      else if (exit === 'dismiss') stream.ingest([{ ...first, state: 'dismissed' }]);
      else if (exit === 'Later mid-read') stream.ingest([mount === 'Later list' ? a : withLater(a)]);
      else if (exit === 'switch card') w.control.showQuestion('b');
      else if (exit === 'newer click') shot().click();
      await flush();
      w.respond();
      finishes[0]();
      await flush(16);
      const label = `${mount} / ${exit}`;
      const opens = exit === 'none' || (exit === 'switch card' && embedded);
      assert.equal(w.ui.view.owner()?.id ?? null, opens ? 'a' : null, label + ': the first click');
      if (opens) {
        assert.deepEqual(w.ui.shown(), ['s1', 's2'], label);
        assert.equal(w.ui.view.owner().origin, 'card', label);
        // A later delivery that leaves the question where it was keeps the Design it opened.
        stream.ingest([b]);
        await flush();
        assert.equal(w.closed.length, 0, label + ': still open after another delivery');
        assert.equal(w.ui.view.owner()?.id, 'a', label);
      }
      if (exit === 'newer click') {
        w.respond();
        finishes[1]();
        await flush(16);
        assert.equal(w.ui.view.owner()?.id, 'a', label + ': the newer click opens Design');
      }
    }
  });
}
