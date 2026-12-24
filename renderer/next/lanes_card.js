'use strict';

const { projectDotAt } = require('../../pentacle-chat-core/src/services/lanesMap.ts');

// Drawing of the lanes card's screens as the phone draws them (`ReadableLanes.tsx`, `RoadMarks.tsx`, `GoalProgress.tsx`), in
// the card's own DOM and the Web theme's tokens. The view models come from `lanes.js`; this file only draws them and
// carries each element's test id.

const SVG_NS = 'http://www.w3.org/2000/svg';

function el(doc, tag, className, parent) {
  const node = doc.createElement(tag);
  if (className) node.className = className;
  if (parent) parent.appendChild(node);
  return node;
}

function actionButton(doc, label, text, className, parent, action) {
  const node = el(doc, 'button', className, parent);
  node.type = 'button';
  node.dataset.lanesAction = action;
  if (label) node.setAttribute('aria-label', label);
  if (text != null) node.textContent = text;
  return node;
}

function svgNode(doc, tag, attrs, parent) {
  const node = doc.createElementNS(SVG_NS, tag);
  for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, String(value));
  if (parent) parent.appendChild(node);
  return node;
}

function svgBox(doc, viewBox, className) {
  const svg = svgNode(doc, 'svg', { viewBox, 'aria-hidden': 'true' });
  if (className) svg.setAttribute('class', className);
  return svg;
}

/* ---------- marks ---------- */

/** A check, as the phone's `Check`. */
function check(doc, className) {
  const svg = svgBox(doc, '0 0 24 24', className);
  svgNode(doc, 'path', { d: 'M5 12.5l4.5 4.5L19 7.5', fill: 'none', stroke: 'currentColor', 'stroke-width': 2.6, 'stroke-linecap': 'round', 'stroke-linejoin': 'round' }, svg);
  return svg;
}

/** Blocked as a shape: a circle struck from bottom left to top right. */
function struck(doc, className) {
  const svg = svgBox(doc, '0 0 100 100', className);
  const r = 41, d = r * Math.SQRT1_2;
  svgNode(doc, 'circle', { cx: 50, cy: 50, r, fill: 'none', stroke: 'currentColor', 'stroke-width': 13 }, svg);
  svgNode(doc, 'line', { x1: 50 - d, y1: 50 + d, x2: 50 + d, y2: 50 - d, stroke: 'currentColor', 'stroke-width': 17 }, svg);
  return svg;
}

/** Waiting as a shape: a ring with a clock hand. */
function clock(doc, className) {
  const svg = svgBox(doc, '0 0 24 24', className);
  svgNode(doc, 'circle', { cx: 12, cy: 12, r: 9.5, fill: 'none', stroke: 'currentColor', 'stroke-width': 2.4 }, svg);
  svgNode(doc, 'path', { d: 'M12 6.5V12h4.5', fill: 'none', stroke: 'currentColor', 'stroke-width': 2.4, 'stroke-linecap': 'round' }, svg);
  return svg;
}

/** A decision as a shape: a diamond. */
function diamond(doc, className) {
  const svg = svgBox(doc, '0 0 24 24', className);
  svgNode(doc, 'path', { d: 'M12 3.5L20.5 12 12 20.5 3.5 12z', fill: 'none', stroke: 'currentColor', 'stroke-width': 2.4, 'stroke-linejoin': 'round' }, svg);
  return svg;
}

/** A goal's badge glyph: a target. */
function target(doc, className) {
  const svg = svgBox(doc, '0 0 24 24', className);
  svgNode(doc, 'circle', { cx: 12, cy: 12, r: 9, fill: 'none', stroke: 'currentColor', 'stroke-width': 2 }, svg);
  svgNode(doc, 'circle', { cx: 12, cy: 12, r: 5, fill: 'none', stroke: 'currentColor', 'stroke-width': 2 }, svg);
  svgNode(doc, 'circle', { cx: 12, cy: 12, r: 1.6, fill: 'currentColor' }, svg);
  return svg;
}

/** An item's or a goal's mark: its kind as a shape. Only a working item's mark pulses; a goal's working mark has a halo. */
function itemMark(doc, kind, { halo = false, pulse = false, testid } = {}) {
  const mark = el(doc, 'span', `next-lanes-im k-${kind}${halo ? ' halo' : ''}${pulse ? ' pulse' : ''}`);
  mark.setAttribute('aria-hidden', 'true');
  mark.dataset.kind = kind;
  if (testid) mark.dataset.testid = testid;
  if (kind === 'done') mark.appendChild(check(doc));
  else if (kind === 'needs') mark.textContent = '?';
  else if (kind === 'blocked') mark.appendChild(struck(doc));
  else if (kind === 'waiting') mark.appendChild(clock(doc));
  else el(doc, 'i', '', mark);
  return mark;
}

/** The needs-you mark: drawn as "?", spoken as "Needs your answer" in the name of the row that holds it (F8). */
function questionMark(doc, parent, testid) {
  const mark = el(doc, 'span', 'next-lanes-qm', parent);
  mark.textContent = '?';
  mark.setAttribute('role', 'img');
  mark.setAttribute('aria-label', 'Needs your answer');
  if (testid) mark.dataset.testid = testid;
  return mark;
}

/** A badge with its progress as an arc from the top: the lane's goals or the goal's items done. */
function progressBadge(doc, { size, fraction, tone = 'green', muted = false, glyph, testid }) {
  const badge = el(doc, 'span', `next-lanes-badge t-${tone}${muted ? ' muted' : ''}`);
  badge.style.width = `${size}px`;
  badge.style.height = `${size}px`;
  if (testid) badge.dataset.testid = testid;
  const svg = svgBox(doc, '0 0 100 100', 'ring');
  const r = 46, c = 2 * Math.PI * r, shown = Math.max(0, Math.min(1, fraction || 0));
  svgNode(doc, 'circle', { class: 'track', cx: 50, cy: 50, r, 'stroke-width': muted ? 3 : 4 }, svg);
  if (!muted && shown > 0) {
    const arc = svgNode(doc, 'circle', { class: 'arc', cx: 50, cy: 50, r, fill: 'none', 'stroke-width': 6, 'stroke-linecap': 'round', 'stroke-dasharray': `${shown * c} ${c}` }, svg);
    if (testid) arc.dataset.testid = `${testid}-arc`;
  }
  badge.appendChild(svg);
  if (glyph) { glyph.classList.add('gly'); badge.appendChild(glyph); }
  return badge;
}

/** A lane's badge: its icon inside the arc of its goals done. */
function laneBadge(doc, deps, { lane, segments, quiet, size, testid }) {
  return progressBadge(doc, { size, fraction: segments && segments.total ? segments.done / segments.total : 0, tone: quiet ? 'muted' : 'green', muted: quiet,
    glyph: deps.glyph(lane), testid });
}

const GOAL_TONE = { blocked: 'yellow', queued: 'muted', waiting: 'muted' };
/** A goal's badge: a target inside the arc of its items done. */
function goalBadge(doc, { goal, goalClass, size, testid }) {
  const glyph = el(doc, 'span', `next-lanes-target${goalClass === 'queued' ? ' muted' : ''}`);
  glyph.appendChild(target(doc));
  return progressBadge(doc, { size, fraction: goal && goal.total ? goal.done / goal.total : 0, tone: GOAL_TONE[goalClass] || 'green', muted: goalClass === 'queued', glyph, testid });
}

/** An item's badge: the page glyph in a ring of its tone. */
function itemBadge(doc, { tone, testid }) {
  const badge = el(doc, 'span', `next-lanes-badge plain t-${tone}`);
  badge.style.width = '34px';
  badge.style.height = '34px';
  if (testid) badge.dataset.testid = testid;
  const glyph = svgBox(doc, '0 0 24 24', 'gly');
  svgNode(doc, 'path', { d: 'M5 3h10l4 4v14H5zM14 3v5h5M8 12h8M8 16h6', fill: 'none', stroke: 'currentColor', 'stroke-width': 2.2, 'stroke-linecap': 'round', 'stroke-linejoin': 'round' }, glyph);
  badge.appendChild(glyph);
  return badge;
}

/** A quiet lane's small ring with its icon, as the phone's `LaneMark`. */
function quietMark(doc, deps, lane, size) {
  const mark = el(doc, 'span', 'next-lanes-qring');
  mark.style.width = `${size}px`;
  mark.style.height = `${size}px`;
  const glyph = deps.glyph(lane);
  glyph.classList.add('gly');
  mark.appendChild(glyph);
  return mark;
}

/* ---------- bars ---------- */

const part = (n, total) => `${total ? Math.max(0, Math.min(1, n / total)) * 100 : 0}%`;

/** One bar in three stretches: finished, being worked on (lighter), blocked (hatched). */
function segBar(doc, parent, segments, { width, testid } = {}) {
  const bar = el(doc, 'span', `next-lanes-seg${width ? ' fixed' : ''}`, parent);
  bar.setAttribute('aria-hidden', 'true');
  if (width) bar.style.width = `${width}px`;
  if (testid) bar.dataset.testid = testid;
  for (const key of ['done', 'moving', 'blocked']) {
    if (!(segments[key] > 0)) continue;
    const stretch = el(doc, 'i', `s-${key}`, bar);
    stretch.style.width = part(segments[key], segments.total);
    if (testid) stretch.dataset.testid = `${testid}-${key}`;
  }
  return bar;
}

/** Bar, count, hours left and the likely day on one line. In a list (`cols`) bars share one width and the day sits at the right. */
function meter(doc, parent, { segments, unit, hours, day, cols = false, hatch = false, testid }) {
  if (!segments.total) {
    const empty = el(doc, 'span', 'next-lanes-meter-empty', parent);
    if (testid) empty.dataset.testid = `${testid}-empty`;
    empty.textContent = 'no items yet';
    return empty;
  }
  const row = el(doc, 'span', `next-lanes-meter${cols ? ' cols' : ''}`, parent);
  if (testid) row.dataset.testid = testid;
  segBar(doc, row, segments, { width: cols ? 92 : undefined, testid: testid && `${testid}-bar` });
  const text = el(doc, 'span', 'next-lanes-meter-label', row);
  if (testid) text.dataset.testid = `${testid}-label`;
  el(doc, 'b', '', text).textContent = `${segments.done}/${segments.total}`;
  text.append(`${unit ? ` ${unit}` : ''}${hours ? ` · ${hours}` : ''}`);
  const dayNode = day ? (() => { const node = el(doc, 'span', `next-lanes-day${hatch ? ' muted' : ''}`); node.textContent = day; return node; })() : null;
  if (dayNode && !cols) { text.append(' · '); text.appendChild(dayNode); }
  if (dayNode && cols) { const right = el(doc, 'span', 'next-lanes-meter-day', row); right.appendChild(dayNode); }
  return row;
}

/** A checks bar; `width` gives the goal screen's short bar with its label after it in capitals. */
function roadBar(doc, parent, { done, total, label, hatch = false, width, testid }) {
  const row = el(doc, 'span', `next-lanes-roadbar${width ? ' short' : ''}`, parent);
  if (testid) row.dataset.testid = testid;
  const bar = el(doc, 'span', `next-lanes-roadbar-bar${hatch ? ' hatch' : ''}`, row);
  bar.setAttribute('aria-hidden', 'true');
  if (width) bar.style.width = `${width}px`;
  const fill = el(doc, 'i', '', bar);
  fill.style.width = part(done, total);
  if (hatch && testid) bar.dataset.testid = `${testid}-hatch`;
  const text = el(doc, 'span', 'next-lanes-roadbar-label', row);
  if (testid) text.dataset.testid = `${testid}-label`;
  el(doc, 'b', '', text).textContent = `${done}/${total}`;
  text.append(label);
  return row;
}

/* ---------- shared parts ---------- */

/** Groups are set apart by their label and by space, never by a rule. */
function sectionLabel(doc, parent, name, count, tone = 'muted') {
  const title = el(doc, 'h3', `next-lanes-label t-${tone}`, parent);
  title.dataset.testid = `next-lanes-section-${name.toLowerCase().replace(/\s+/g, '-')}`;
  title.textContent = `${name}${count != null ? ` · ${count}` : ''}`;
  return title;
}

const CHEVRON = 'M9 6l6 6-6 6';
/** A fold: its name, its count and a chevron that turns when it is open. */
function fold(doc, parent, { id, text, count, expanded, action, key }) {
  const button = actionButton(doc, null, null, `next-lanes-fold${expanded ? ' open' : ''}`, parent, action);
  button.dataset.testid = id;
  if (key) button.dataset.foldKey = key;
  if (expanded !== undefined) button.setAttribute('aria-expanded', String(!!expanded));
  el(doc, 'span', 'next-lanes-fold-text', button).textContent = text;
  if (count != null) el(doc, 'span', 'next-lanes-fold-count', button).textContent = String(count);
  const chevron = svgBox(doc, '0 0 24 24', 'next-lanes-chevron');
  svgNode(doc, 'path', { d: CHEVRON, fill: 'none', stroke: 'currentColor', 'stroke-width': 2.2, 'stroke-linecap': 'round', 'stroke-linejoin': 'round' }, chevron);
  button.appendChild(chevron);
  return button;
}

/* ---------- home ---------- */

/** The lane card of the first page. Pressing it opens the lane's page. */
function laneCard(doc, parent, card, deps) {
  const wrap = el(doc, 'div', `next-lanes-card-wrap${card.quiet ? ' quiet' : ''}`, parent);
  wrap.dataset.testid = `next-lanes-card-${card.laneId}`;
  wrap.dataset.laneId = card.laneId;
  const open = actionButton(doc, null, null, `next-lanes-card next-lanes-row-${card.cls}`, wrap, 'open-lane');
  open.dataset.laneId = card.laneId;
  open.appendChild(laneBadge(doc, deps, { lane: card.view, segments: card.segments, quiet: card.quiet, size: 36, testid: `next-lanes-badge-${card.laneId}` }));
  const copy = el(doc, 'span', 'next-lanes-card-copy', open);
  const head = el(doc, 'span', 'next-lanes-card-head', copy);
  el(doc, 'span', 'next-lanes-row-title', head).textContent = card.lane.title;
  if (card.question) questionMark(doc, head, `next-lanes-question-${card.laneId}`);
  if (card.age) el(doc, 'span', `next-lanes-age${card.cls === 'working' ? ' working' : ''}`, head).textContent = card.age;
  const line = el(doc, 'span', 'next-lanes-card-line', copy);
  line.dataset.testid = `next-lanes-line-${card.laneId}`;
  line.textContent = card.line;
  if (card.segments) meter(doc, copy, { segments: card.segments, unit: 'goals', hours: card.hours, testid: `next-lanes-meter-${card.laneId}` });
  for (const goal of card.lead) {
    const row = el(doc, 'span', `next-lanes-gline${goal.goalClass === 'working' ? ' cur' : ''}`, copy);
    row.dataset.testid = `next-lanes-goal-line-${card.laneId}-${goal.key}`;
    row.appendChild(itemMark(doc, goal.mark, { halo: true }));
    el(doc, 'span', 'gl', row).textContent = goal.title;
    const right = el(doc, 'span', `gm${goal.blocked ? ' blocked' : ''}`, row);
    if (goal.blocked) right.textContent = 'blocked';
    else {
      if (goal.hours) right.append(goal.hours);
      if (goal.hours && goal.day) right.append(' · ');
      if (goal.day) el(doc, 'span', 'next-lanes-day', right).textContent = goal.day;
    }
  }
  return wrap;
}

/** A project's mark with its dotted round and one dot per lane. */
function cluster(doc, entry, size, deps) {
  const quiet = entry.cls !== 'working' && entry.cls !== 'moving';
  const wrap = el(doc, 'span', `next-lanes-pmark${quiet ? ' quiet' : ''}`);
  wrap.dataset.testid = `next-lanes-project-mark-${entry.id}`;
  wrap.style.width = `${size}px`;
  wrap.style.height = `${size}px`;
  const glyph = deps.glyph(entry.glyphSubject);
  glyph.classList.add('gly');
  wrap.appendChild(glyph);
  const halo = svgBox(doc, '0 0 38 38', 'halo');
  const ring = svgNode(doc, 'circle', { cx: 19, cy: 19, r: 17, fill: 'none', stroke: 'currentColor', 'stroke-dasharray': '1.5 3.5' }, halo);
  ring.dataset.testid = `next-lanes-project-ring-${entry.id}`;
  wrap.appendChild(halo);
  entry.members.forEach((member, index) => {
    const at = projectDotAt({ x: 0, y: -1 }, size, index, entry.members.length);
    const busy = member.cls === 'working' || member.cls === 'moving';
    const dot = el(doc, 'i', `next-lanes-pdot ${member.question ? 'q' : busy ? 'busy' : 'quiet'}`, wrap);
    dot.dataset.testid = `next-lanes-project-dot-${member.lane.lane_id}`;
    dot.dataset.kind = member.question ? 'needs-you' : member.cls;
    dot.style.left = `${size / 2 + at.x}px`;
    dot.style.top = `${size / 2 + at.y + 1}px`;
  });
  return wrap;
}

/** A project in the list: a heading that does nothing when pressed, with its lanes under it joined by one line. */
function projectGroup(doc, parent, entry, deps) {
  const quiet = entry.cls !== 'working' && entry.cls !== 'moving';
  const group = el(doc, 'section', `next-lanes-pgroup${quiet ? ' quiet' : ''}`, parent);
  group.dataset.testid = `next-lanes-project-${entry.id}`;
  group.dataset.projectId = entry.id;
  const head = el(doc, 'div', 'next-lanes-phead', group);
  head.appendChild(cluster(doc, entry, 20, deps));
  el(doc, 'span', 'next-lanes-ptitle', head).textContent = entry.title;
  if (entry.age) { const age = el(doc, 'span', 'next-lanes-age', head); age.dataset.testid = `next-lanes-project-age-${entry.id}`; age.textContent = entry.age; }
  const body = el(doc, 'div', 'next-lanes-pbody', group);
  body.dataset.testid = `next-lanes-project-cards-${entry.id}`;
  const line = el(doc, 'span', 'next-lanes-pline', body);
  line.dataset.testid = `next-lanes-project-line-${entry.id}`;
  const cards = el(doc, 'div', 'next-lanes-pcards', body);
  for (const card of entry.lanes) laneCard(doc, cards, card, deps);
  return group;
}

/** A folded lane: a small mark, its title, its question mark and its age or parked day. */
function foldRow(doc, parent, row, deps) {
  const button = actionButton(doc, null, null, 'next-lanes-fold-row', parent, 'open-lane');
  button.dataset.testid = `next-lanes-fold-row-${row.laneId}`;
  button.dataset.laneId = row.laneId;
  button.appendChild(quietMark(doc, deps, row.view, 26));
  el(doc, 'span', 'next-lanes-fold-title', button).textContent = row.title;
  if (row.question) questionMark(doc, button, `next-lanes-question-${row.laneId}`);
  el(doc, 'span', 'next-lanes-fold-gap', button);
  if (row.when) el(doc, 'span', 'next-lanes-fold-when', button).textContent = row.when;
  return button;
}

/** The first page: the map, the updates tile, the busy sections, then the quiet and parked folds. */
function drawHome(doc, body, model, ui, deps) {
  const home = el(doc, 'div', 'next-lanes-home', body);
  home.dataset.testid = 'next-lanes-home';
  home.appendChild(deps.map.el);
  if (model.tile && deps.updatesTile) deps.updatesTile(home, model.tile);
  if (model.empty) { const empty = el(doc, 'p', 'next-lanes-empty', home); empty.dataset.testid = 'next-lanes-empty'; empty.textContent = 'No open lanes'; }
  for (const section of model.sections) {
    if (!section.count) continue;
    const wrap = el(doc, 'section', 'next-lanes-home-section', home);
    wrap.dataset.testid = `next-lanes-group-${section.cls}`;
    sectionLabel(doc, wrap, section.name, section.count, section.cls === 'working' ? 'green' : 'muted');
    const list = el(doc, 'div', 'next-lanes-list', wrap);
    for (const entry of section.entries) {
      if (entry.project) projectGroup(doc, list, entry, deps);
      else laneCard(doc, list, entry.lanes[0], deps);
    }
  }
  const folds = el(doc, 'div', 'next-lanes-folds', home);
  folds.dataset.testid = 'next-lanes-folds';
  for (const [key, text, rows, open] of [['quiet', 'Quiet lanes', model.quiet, ui.folds.has('quiet')], ['parked', 'Parked lanes', model.parked, ui.folds.has('parked')]]) {
    if (!rows.length) continue;
    fold(doc, folds, { id: `next-lanes-fold-${key}`, text, count: rows.length, expanded: open, action: 'toggle-fold', key });
    if (!open) continue;
    const list = el(doc, 'div', 'next-lanes-fold-rows', folds);
    list.dataset.testid = `next-lanes-fold-${key}-rows`;
    for (const row of rows) foldRow(doc, list, row, deps);
  }
  return home;
}

/* ---------- page states ---------- */

/** A still loader line: its words for a screen reader, nothing that moves. */
function loading(doc, parent, id, text) {
  const node = el(doc, 'p', 'next-lanes-loading', parent);
  node.dataset.testid = id;
  node.setAttribute('role', 'progressbar');
  node.setAttribute('aria-busy', 'true');
  node.setAttribute('aria-label', text);
  node.textContent = text;
  return node;
}

/** "<error> · Retry" as one button. */
function retryLine(doc, parent, { id, error, laneId, kind, goalId }) {
  const button = actionButton(doc, null, `${error} · Retry`, 'next-lanes-retry-line', parent, 'retry');
  button.dataset.testid = id;
  button.dataset.laneId = laneId;
  button.dataset.readKind = kind;
  if (goalId) button.dataset.goalId = goalId;
  return button;
}

/** A labelled fact: the label in capitals on the left, its text on the right. */
function factRow(doc, parent, { key, name, text, tone = 'green', textTone = 'text', testid }) {
  const row = el(doc, 'div', 'next-lanes-factrow', parent);
  if (testid) row.dataset.testid = testid;
  row.dataset.key = key;
  el(doc, 'span', `next-lanes-factrow-label t-${tone}`, row).textContent = name;
  el(doc, 'span', `next-lanes-factrow-text t-${textTone}`, row).textContent = text;
  return row;
}

/* ---------- lane: its goals by state ---------- */

/** A goal of the lane screen: mark, title and age, its newest line, and the bar with hours and day. Pressing it opens the goal. */
function goalRow(doc, parent, row, laneId) {
  const button = actionButton(doc, null, null, `next-lanes-goalrow g-${row.goalClass}`, parent, 'open-goal');
  button.dataset.testid = `next-lanes-goal-head-${row.key}`;
  button.dataset.laneId = laneId;
  if (row.goalId) button.dataset.goalId = row.goalId;
  else button.dataset.defaultGoal = 'true';
  button.dataset.goalTitle = row.title;
  button.appendChild(itemMark(doc, row.mark, { halo: true, testid: `next-lanes-goal-mark-${row.key}-${row.goalClass}` }));
  const copy = el(doc, 'span', 'next-lanes-goalrow-copy', button);
  const head = el(doc, 'span', 'next-lanes-goalrow-head', copy);
  el(doc, 'span', 'next-lanes-goalrow-title', head).textContent = row.title;
  if (row.age) el(doc, 'span', `next-lanes-goalrow-age${row.goalClass === 'working' ? ' working' : ''}`, head).textContent = row.age;
  if (row.line) { const line = el(doc, 'span', 'next-lanes-goalrow-line', copy); line.dataset.testid = `next-lanes-goal-line-${row.key}`; line.textContent = row.line; }
  meter(doc, copy, { segments: row.segments, hours: row.hours, day: row.day, hatch: row.goalClass === 'waiting', cols: true, testid: `next-lanes-goal-meter-${row.key}` });
  return button;
}

/** A folded list of goals: one line each with its word on the right. */
function foldedGoals(doc, parent, { id, key = id, label, rows, open, laneId }) {
  if (!rows.length) return;
  fold(doc, parent, { id, text: label, count: rows.length, expanded: open, action: 'toggle-fold', key });
  if (!open) return;
  const list = el(doc, 'div', 'next-lanes-fold-rows', parent);
  list.dataset.testid = `${id}-rows`;
  for (const row of rows) {
    const button = actionButton(doc, null, null, 'next-lanes-fold-row', list, 'open-goal');
    button.dataset.testid = `${id}-row-${row.key}`;
    button.dataset.laneId = laneId;
    if (row.goalId) button.dataset.goalId = row.goalId;
    else button.dataset.defaultGoal = 'true';
    button.dataset.goalTitle = row.title;
    button.appendChild(itemMark(doc, row.goalClass === 'done' ? 'done' : 'later'));
    el(doc, 'span', 'next-lanes-fold-title', button).textContent = row.title;
    el(doc, 'span', 'next-lanes-fold-gap', button);
    el(doc, 'span', 'next-lanes-fold-when', button).textContent = row.word;
  }
}

/**
 * A slice of the lane: one button with its name, its state line under it, and its count and chevron on the right, spoken
 * as name, count and state line. Opened, it shows its open goals as the lane's goal rows in state order without state
 * headings, then its own Parked and Finished folds, beside one accent line from the heading to its last row.
 */
function sliceSection(doc, parent, slice, ui, laneId) {
  const key = `slice:${slice.sliceId}`;
  const open = ui.folds.has(key);
  const wrap = el(doc, 'section', `next-lanes-slice${open ? ' open' : ''}`, parent);
  wrap.dataset.testid = `next-lanes-slice-${slice.sliceId}`;
  const head = actionButton(doc, [slice.name, slice.count, slice.stateLine].filter(Boolean).join(', '), null, 'next-lanes-slice-head', wrap, 'toggle-slice');
  head.dataset.testid = `next-lanes-slice-head-${slice.sliceId}`;
  head.dataset.foldKey = key;
  head.setAttribute('aria-expanded', String(open));
  const copy = el(doc, 'span', 'next-lanes-slice-copy', head);
  el(doc, 'span', 'next-lanes-slice-name', copy).textContent = slice.name;
  if (slice.stateLine) { const line = el(doc, 'span', 'next-lanes-slice-states', copy); line.dataset.testid = `next-lanes-slice-states-${slice.sliceId}`; line.textContent = slice.stateLine; }
  const count = el(doc, 'span', 'next-lanes-slice-count', head);
  count.dataset.testid = `next-lanes-slice-count-${slice.sliceId}`;
  count.textContent = slice.count;
  const chevron = svgBox(doc, '0 0 24 24', 'next-lanes-chevron');
  svgNode(doc, 'path', { d: CHEVRON, fill: 'none', stroke: 'currentColor', 'stroke-width': 2.2, 'stroke-linecap': 'round', 'stroke-linejoin': 'round' }, chevron);
  head.appendChild(chevron);
  if (!open) return;
  const body = el(doc, 'div', 'next-lanes-slice-rows', wrap);
  body.dataset.testid = `next-lanes-slice-rows-${slice.sliceId}`;
  for (const row of slice.rows) goalRow(doc, body, row, laneId);
  for (const [part, label, rows] of [['parked', 'Parked', slice.parkedGoals], ['finished', 'Finished', slice.finishedGoals]]) {
    foldedGoals(doc, body, { id: `next-lanes-slice-${slice.sliceId}-${part}`, key: `${key}:${part}`, label, rows, open: ui.folds.has(`${key}:${part}`), laneId });
  }
}

/** A lane's page: the lead, ownership, bar and counts, its questions and updates, its slices, then its other open goals by state and the folds. */
function drawLanePage(doc, body, model, ui, deps) {
  const laneId = model.lane.lane_id;
  // The lane's question cards come from the questions feed, not from the lane read: they are drawn above the line that
  // stands for the page in every state, so an open card keeps its place while the lane is read.
  if (model.state === 'waiting' || model.state === 'error' || model.state === 'loading' || model.error) {
    if (deps.questions) deps.questions(body);
    if (model.state === 'waiting') { const wait = el(doc, 'p', 'next-lanes-wait', body); wait.dataset.testid = 'next-lanes-connection-wait'; wait.textContent = 'Waiting for connection'; }
    // As the phone: a failed refresh shows its retry line in place of the page, even while the detail is held (F13).
    else if (model.state === 'error' || model.error) retryLine(doc, body, { id: 'next-lanes-detail-retry', error: model.error, laneId, kind: 'members' });
    else loading(doc, body, 'next-lanes-lane-loading', 'Loading lane');
    return;
  }
  const page = el(doc, 'div', 'next-lanes-lane', body);
  page.dataset.testid = 'next-lanes-lane';
  const lead = el(doc, 'p', 'next-lanes-lead', page);
  lead.dataset.testid = 'next-lanes-lane-lead';
  lead.textContent = model.leadText;
  if (deps.ownership) deps.ownership(page);
  if (model.segments) meter(doc, page, { segments: model.segments, unit: 'goals', hours: model.hours, testid: 'next-lanes-lane-meter' });
  if (model.countsLine) { const counts = el(doc, 'p', 'next-lanes-lane-counts', page); counts.dataset.testid = 'next-lanes-lane-counts'; counts.textContent = model.countsLine; }
  if (!model.complete) loading(doc, page, 'next-lanes-members-paging', 'Loading more specs');
  if (deps.questions) deps.questions(page);
  if (model.tile && deps.updatesTile) deps.updatesTile(page, model.tile);
  for (const slice of model.slices || []) sliceSection(doc, page, slice, ui, laneId);
  for (const group of model.groups) {
    const wrap = el(doc, 'section', 'next-lanes-goal-group', page);
    wrap.dataset.testid = `next-lanes-lane-group-${group.goalClass}`;
    sectionLabel(doc, wrap, group.name, group.rows.length, group.goalClass === 'working' ? 'green' : group.goalClass === 'blocked' ? 'yellow' : 'muted');
    for (const row of group.rows) goalRow(doc, wrap, row, laneId);
  }
  const folds = el(doc, 'div', 'next-lanes-folds', page);
  foldedGoals(doc, folds, { id: 'next-lanes-fold-parked-goals', label: 'Parked', rows: model.parkedGoals, open: ui.folds.has('next-lanes-fold-parked-goals'), laneId });
  foldedGoals(doc, folds, { id: 'next-lanes-fold-finished-goals', label: 'Finished', rows: model.finishedGoals, open: ui.folds.has('next-lanes-fold-finished-goals'), laneId });
  if (model.finishedEarlierRows.length) {
    const open = ui.folds.has('next-lanes-finished-earlier');
    fold(doc, folds, { id: 'next-lanes-finished-earlier', text: 'Finished earlier', count: model.finishedEarlierRows.length, expanded: open, action: 'toggle-fold', key: 'next-lanes-finished-earlier' });
    if (open) itemList(doc, folds, { id: 'next-lanes-finished-earlier', members: model.finishedEarlierRows, cap: 6, ui, laneId, goalId: null, goalTitle: null, live: false });
  }
}

/* ---------- goal: every item it holds ---------- */

/** An item row: mark, title and age or estimate, one sentence, and its checks while it is open. Pressing it opens the item. */
function itemRow(doc, parent, row, { laneId, goalId, goalTitle, live }) {
  const button = actionButton(doc, null, null, `next-lanes-itemrow k-${row.kind}`, parent, 'open-spec');
  button.dataset.testid = `next-lanes-spec-row-${row.specId}`;
  button.dataset.laneId = laneId;
  button.dataset.specId = row.specId;
  button.dataset.specTitle = row.title;
  if (goalId) button.dataset.goalId = goalId;
  if (goalTitle) button.dataset.goalTitle = goalTitle;
  button.appendChild(itemMark(doc, row.kind, { pulse: row.kind === 'working' && live, testid: `next-lanes-item-mark-${row.specId}-${row.kind}` }));
  const copy = el(doc, 'span', 'next-lanes-itemrow-copy', button);
  const head = el(doc, 'span', 'next-lanes-itemrow-head', copy);
  el(doc, 'span', 'next-lanes-itemrow-title', head).textContent = row.title;
  if (row.right) { const right = el(doc, 'span', `next-lanes-itemrow-right${row.kind === 'working' ? ' working' : ''}`, head); right.dataset.testid = `next-lanes-spec-right-${row.specId}`; right.textContent = row.right; }
  if (row.sentence) el(doc, 'span', `next-lanes-itemrow-line${row.yellow ? ' attention' : ''}`, copy).textContent = row.sentence;
  if (row.checks) roadBar(doc, copy, { ...row.checks, width: 96, testid: `next-lanes-spec-checks-${row.specId}` });
  return button;
}

/** A list that really opens: the first `cap` rows, then the rest in place. */
function itemList(doc, parent, { id, members, cap, ui, laneId, goalId, goalTitle, live }) {
  const all = ui.folds.has(`${id}-more`);
  for (const row of all ? members : members.slice(0, cap)) itemRow(doc, parent, row, { laneId, goalId, goalTitle, live });
  if (members.length > cap && !all) fold(doc, parent, { id: `${id}-more`, text: `Show ${members.length - cap} more`, action: 'toggle-fold', key: `${id}-more` });
}

/** A goal's page: its lead line, bar, meta and facts, then its items by kind, then its holds. */
function drawGoalPage(doc, body, model, ui, deps) {
  const laneId = model.lane.lane_id;
  const page = el(doc, 'div', 'next-lanes-goal', body);
  page.dataset.testid = 'next-lanes-goal';
  if (model.parkedLine) { const parked = el(doc, 'p', 'next-lanes-parked-line', page); parked.dataset.testid = 'next-lanes-goal-parked-reason'; parked.textContent = model.parkedLine; }
  if (model.summary) { const lead = el(doc, 'p', 'next-lanes-lead', page); lead.dataset.testid = 'next-lanes-goal-lead'; lead.textContent = model.summary; }
  if (!model.complete) loading(doc, page, 'next-lanes-members-paging', 'Loading more specs');
  if (model.error) retryLine(doc, page, { id: 'next-lanes-goal-retry', error: model.error, laneId, kind: model.goalId ? 'goal' : 'members', goalId: model.goalId });
  if (model.segments && model.segments.total > 0) meter(doc, page, { segments: model.segments, unit: 'done', hours: model.hours, day: model.day, hatch: model.goalClass === 'waiting', testid: 'next-lanes-goal-bar' });
  else { const none = el(doc, 'p', 'next-lanes-goal-none', page); none.dataset.testid = 'next-lanes-goal-no-items'; none.textContent = 'No items yet. The first one is not written.'; }
  if (model.meta) { const meta = el(doc, 'p', 'next-lanes-goal-meta', page); meta.dataset.testid = 'next-lanes-goal-meta'; meta.textContent = model.meta; }
  if (model.facts.length) {
    const facts = el(doc, 'div', 'next-lanes-goal-facts', page);
    facts.dataset.testid = 'next-lanes-goal-facts';
    for (const fact of model.facts) factRow(doc, facts, { key: fact.key, name: fact.name, text: fact.text, tone: fact.key === 'blocked' ? 'yellow' : 'green', textTone: fact.key === 'next' ? 'dim' : 'text', testid: `next-lanes-goal-fact-${fact.key}` });
  }
  if (deps.questions) deps.questions(page);
  const where = { laneId, goalId: model.goalId, goalTitle: model.title, live: model.live };
  for (const group of model.itemGroups) {
    const wrap = el(doc, 'section', 'next-lanes-item-group', page);
    wrap.dataset.testid = `next-lanes-goal-group-${group.id}`;
    sectionLabel(doc, wrap, group.name, group.rows.length, group.tone);
    itemList(doc, wrap, { id: `next-lanes-goal-${group.id}`, members: group.rows, cap: group.cap, ui, ...where });
  }
  if (deps.goalHolds) deps.goalHolds(page);
}

/* ---------- item ---------- */

/** An item's page: summary, stage and meta, its checks bar and trouble, its facts, checks left and passed, and its recent trail. */
function drawItemPage(doc, body, model, ui, deps) {
  const page = el(doc, 'div', 'next-lanes-item', body);
  page.dataset.testid = 'next-lanes-spec';
  if (!model.member) {
    // The item's question cards come from the questions feed: they stay above the loading or retry line.
    if (deps.questions) deps.questions(page);
    if (model.error) retryLine(doc, page, { id: 'next-lanes-detail-retry', error: model.error, laneId: model.lane.lane_id, kind: model.routeGoalId ? 'goal' : 'members', goalId: model.routeGoalId });
    else loading(doc, page, 'next-lanes-item-loading', 'Loading lane');
    return;
  }
  // A failed read again keeps the item it showed, with the retry line above it and its question cards above that.
  const questions = deps.questions;
  if (model.error) {
    if (questions) questions(page);
    retryLine(doc, page, { id: 'next-lanes-detail-retry', error: model.error, laneId: model.lane.lane_id, kind: model.routeGoalId ? 'goal' : 'members', goalId: model.routeGoalId });
  }
  if (model.summary) { const summary = el(doc, 'p', 'next-lanes-item-summary', page); summary.textContent = model.summary; }
  if (model.stage || model.meta) {
    const line = el(doc, 'div', 'next-lanes-item-stageline', page);
    if (model.stage) { const chip = el(doc, 'span', `next-lanes-item-stage t-${model.stageTone}`, line); chip.dataset.testid = 'next-lanes-item-stage'; chip.textContent = model.stage; }
    if (model.meta) { const meta = el(doc, 'span', 'next-lanes-item-meta', line); meta.dataset.testid = 'next-lanes-item-meta'; meta.textContent = model.meta; }
  }
  if (model.checks) roadBar(doc, page, { ...model.checks, testid: 'next-lanes-spec-bar' });
  if (model.trouble) { const trouble = el(doc, 'p', 'next-lanes-item-trouble', page); trouble.dataset.testid = 'next-lanes-item-trouble'; trouble.textContent = model.trouble; }
  if (questions && !model.error) questions(page);
  for (const fact of model.facts) factRow(doc, page, { key: fact.key, name: fact.name, text: fact.text, tone: fact.yellow ? 'yellow' : 'green', testid: `next-lanes-spec-fact-${fact.key}` });
  if (deps.youSaid) deps.youSaid(page);
  if (model.checksLeft) {
    sectionLabel(doc, page, 'Checks left', model.criteriaLeft.length, 'green');
    for (const item of model.criteriaLeft) el(doc, 'p', 'next-lanes-check-left', page).textContent = `○  ${item.title}`;
    if (model.criteriaPassed.length) {
      if (ui.folds.has(`passed:${model.specId}`)) for (const item of model.criteriaPassed) el(doc, 'p', 'next-lanes-check-passed', page).textContent = `✓  ${item.title}`;
      else fold(doc, page, { id: 'next-lanes-spec-passed-open', text: `Show ${model.criteriaPassed.length} passed`, action: 'toggle-fold', key: `passed:${model.specId}` });
    }
  }
  if (model.recent.length) {
    sectionLabel(doc, page, 'Recent');
    for (const item of model.recent) el(doc, 'p', 'next-lanes-recent-line', page).textContent = item;
  }
}

module.exports = {
  drawGoalPage, drawHome, drawItemPage, drawLanePage, fold, goalBadge, itemBadge, itemMark, laneBadge, laneCard, meter, progressBadge, projectGroup, questionMark, roadBar, sectionLabel, segBar,
};
