'use strict';

const { projectDotAt } = require('../../pentacle-chat-core/src/services/lanesMap.ts');
const { readableAge, readableDay, readableHours, readableSentence, readableStopWord } = require('../../pentacle-chat-core/src/services/readableLanes.ts');
const { readableItemStage } = require('../../pentacle-chat-core/src/services/webLaneStatus.ts');

// Drawing of the lanes card's first page and a lane's page: the phone's `LaneCard`, project group and road of stops, in the
// card's own DOM. The view models come from `lanes.js`; this file only draws them and carries each element's test id.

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
  node.setAttribute('aria-label', label);
  if (text != null) node.textContent = text;
  return node;
}

/** A goal's ring: its number among the goals not yet finished, an arc for progress, hatching for blocked work. */
function numRing(doc, line, size) {
  const kind = line.goalClass === 'done' ? 'done' : line.goalClass === 'working' || line.goalClass === 'moving' ? 'now'
    : line.goalClass === 'blocked' ? 'blocked' : line.goalClass === 'waiting' ? 'waiting' : line.position === 'next' ? 'next' : 'later';
  const ring = el(doc, 'span', `next-lanes-nr s-${kind}${line.goalClass === 'blocked' || line.needsYou ? ' warn' : ''}${line.goalClass === 'blocked' ? ' hatch' : ''}`);
  ring.dataset.kind = line.goalClass;
  ring.dataset.size = String(size);
  ring.style.width = `${size}px`;
  ring.style.height = `${size}px`;
  const svg = doc.createElementNS(SVG_NS, 'svg');
  svg.setAttribute('aria-hidden', 'true');
  svg.setAttribute('viewBox', '0 0 100 100');
  const base = doc.createElementNS(SVG_NS, 'circle');
  base.setAttribute('class', 'base'); base.setAttribute('cx', '50'); base.setAttribute('cy', '50'); base.setAttribute('r', '44');
  base.setAttribute('stroke-width', kind === 'now' ? '5' : '4');
  if (kind === 'later') base.setAttribute('stroke-dasharray', '5 9');
  svg.appendChild(base);
  if (kind === 'now' || kind === 'blocked') {
    const c = 2 * Math.PI * 44;
    const arc = doc.createElementNS(SVG_NS, 'circle');
    arc.setAttribute('cx', '50'); arc.setAttribute('cy', '50'); arc.setAttribute('r', '44'); arc.setAttribute('fill', 'none');
    arc.setAttribute('stroke', 'currentColor'); arc.setAttribute('stroke-width', '8'); arc.setAttribute('stroke-linecap', 'round');
    arc.setAttribute('stroke-dasharray', `${Math.max(0.03, Math.min(1, line.fraction)) * c} ${c}`);
    svg.appendChild(arc);
  }
  ring.appendChild(svg);
  const label = el(doc, 'b', '', ring);
  label.style.fontSize = `${Math.max(10, size * 0.44)}px`;
  label.textContent = kind === 'done' ? '✓' : line.number != null ? String(line.number) : '';
  return ring;
}

function pips(doc, parent, dots) {
  const row = el(doc, 'span', 'next-lanes-pips', parent);
  row.setAttribute('aria-hidden', 'true');
  dots.dots.forEach((dot, index) => {
    if (index) el(doc, 'i', `next-lanes-plink${dot === 'done' ? ' solid' : ''}`, row);
    const pip = el(doc, 'i', `next-lanes-pip s-${dot}`, row);
    pip.dataset.kind = dot;
  });
  if (dots.more > 0) el(doc, 'span', 'next-lanes-pips-more', row).textContent = `+${dots.more}`;
  return row;
}

/** The lane card of the first page. Pressing it opens the lane's page. */
function laneCard(doc, parent, card, deps) {
  const quiet = card.cls === 'idle' || card.cls === 'paused' || card.cls === 'parked';
  const wrap = el(doc, 'div', `next-lanes-card-wrap${quiet ? ' quiet' : ''}`, parent);
  wrap.dataset.testid = `next-lanes-card-${card.laneId}`;
  wrap.dataset.laneId = card.laneId;
  if (card.goalsReadNeeded) wrap.dataset.goalsReadNeeded = 'true';
  const open = actionButton(doc, card.lane.title, null, `next-lanes-card next-lanes-row-${card.cls}${card.cls === 'working' ? ' working' : ''}`, wrap, 'open-lane');
  open.dataset.laneId = card.laneId;
  const mark = el(doc, 'span', 'next-lanes-card-mark', open);
  mark.appendChild(deps.mark({ lane: card.lane, size: 36, on: !quiet, fracs: card.fracs }));
  const copy = el(doc, 'span', 'next-lanes-card-copy', open);
  const head = el(doc, 'span', 'next-lanes-card-head', copy);
  el(doc, 'span', 'next-lanes-row-title', head).textContent = card.lane.title;
  if (card.question) {
    const q = el(doc, 'span', 'next-lanes-question-mark', head);
    q.textContent = '?';
    q.setAttribute('aria-label', 'Needs your answer');
    el(doc, 'span', 'next-lanes-waiting', head).textContent = 'Waiting on you';
  }
  if (card.age) el(doc, 'span', `next-lanes-age${card.cls === 'working' ? ' working' : ''}`, head).textContent = card.age;
  const state = el(doc, 'span', 'next-lanes-state', copy);
  state.dataset.testid = `next-lanes-state-${card.laneId}`;
  state.textContent = card.lifecycle || '';
  if (card.dots.dots.length || card.dots.more) {
    const row = pips(doc, copy, card.dots);
    row.dataset.testid = `next-lanes-dots-${card.laneId}`;
  }
  if (card.lead.length) {
    for (const line of card.lead) {
      const row = el(doc, 'span', `next-lanes-gline${line.goalClass === 'working' ? ' cur' : ''}`, copy);
      row.dataset.testid = `next-lanes-goal-line-${card.laneId}-${line.goalId}`;
      row.appendChild(numRing(doc, line, 18));
      el(doc, 'span', 'gl', row).textContent = line.title;
      el(doc, 'span', `gm${line.blocked ? ' blocked' : ''}`, row).textContent = `${line.blocked ? 'blocked · ' : ''}${line.done}/${line.total}`;
    }
  } else if (card.goalsState) {
    const note = el(doc, 'span', 'next-lanes-goals-state', copy);
    note.dataset.testid = `next-lanes-goals-state-${card.laneId}`;
    note.textContent = card.goalsState;
  }
  if (card.more > 0) el(doc, 'span', 'next-lanes-gmore', copy).textContent = `+${card.more} more in progress`;
  if (card.retry) deps.appendRetry(doc, wrap, true, card.laneId, 'goals');
  return wrap;
}

/** A project's mark with its dotted round and one dot per lane. */
function cluster(doc, entry, size, deps) {
  const on = entry.cls === 'working' || entry.cls === 'moving';
  const wrap = el(doc, 'span', `next-lanes-cluster${on ? ' on' : ''}`);
  wrap.style.width = `${size}px`;
  wrap.style.height = `${size}px`;
  wrap.appendChild(deps.mark({ project: entry.project, size, on }));
  const halo = doc.createElementNS(SVG_NS, 'svg');
  halo.setAttribute('class', 'halo'); halo.setAttribute('aria-hidden', 'true');
  const h = size + 14;
  halo.setAttribute('width', String(h)); halo.setAttribute('height', String(h)); halo.setAttribute('viewBox', `0 0 ${h} ${h}`);
  const circle = doc.createElementNS(SVG_NS, 'circle');
  circle.setAttribute('cx', String(h / 2)); circle.setAttribute('cy', String(h / 2)); circle.setAttribute('r', String(h / 2 - 0.5));
  circle.setAttribute('fill', 'none'); circle.setAttribute('stroke', 'currentColor'); circle.setAttribute('stroke-dasharray', '1.5 3.5');
  halo.appendChild(circle);
  wrap.appendChild(halo);
  entry.members.forEach((member, index) => {
    const at = projectDotAt({ x: 0, y: -1 }, size, index, entry.members.length);
    const busy = member.cls === 'working' || member.cls === 'moving';
    const dot = el(doc, 'i', `next-lanes-sat ${busy ? 'busy' : 'quiet'}${member.question ? ' q' : ''}`, wrap);
    dot.dataset.testid = `next-lanes-project-dot-${member.lane.lane_id}`;
    dot.dataset.kind = member.question ? 'needs-you' : member.cls;
    dot.style.left = `${size / 2 + at.x}px`;
    dot.style.top = `${size / 2 + at.y + 1}px`;
  });
  return wrap;
}

/** A project in the list: a heading that does nothing when pressed, with its lanes under it joined by one line. */
function projectGroup(doc, parent, entry, deps) {
  const quiet = entry.cls === 'idle' || entry.cls === 'paused';
  const group = el(doc, 'section', `next-lanes-pgroup${quiet ? ' quiet' : ''}`, parent);
  group.dataset.testid = `next-lanes-project-${entry.id}`;
  group.dataset.projectId = entry.id;
  const head = el(doc, 'div', 'next-lanes-phead', group);
  head.appendChild(cluster(doc, entry, 20, deps));
  el(doc, 'span', 'next-lanes-row-title', head).textContent = entry.title;
  if (entry.age) el(doc, 'span', 'next-lanes-age', head).textContent = entry.age;
  const body = el(doc, 'div', 'next-lanes-pbody', group);
  for (const card of entry.lanes) laneCard(doc, body, card, deps);
  return group;
}

/** The first page: the map, then the sections, then the Parked fold. */
function drawHome(doc, body, model, ui, deps) {
  const home = el(doc, 'div', 'next-lanes-home', body);
  home.dataset.testid = 'next-lanes-home';
  home.appendChild(deps.map.el);
  for (const section of model.sections) {
    if (!section.count) continue;
    const wrap = el(doc, 'section', `next-lanes-section next-lanes-home-section`, home);
    wrap.dataset.testid = `next-lanes-section-${section.cls}`;
    const title = el(doc, 'h3', 'next-lanes-section-title', wrap);
    title.textContent = section.name;
    el(doc, 'span', 'next-lanes-section-count', title).textContent = String(section.count);
    const list = el(doc, 'div', 'next-lanes-list', wrap);
    for (const entry of section.entries) {
      if (entry.project) projectGroup(doc, list, entry, deps);
      else laneCard(doc, list, entry.lanes[0], deps);
    }
  }
  if (model.parked.length) {
    const fold = actionButton(doc, `Parked · ${model.parked.length}`, `Parked · ${model.parked.length} ${ui.parkedOpen ? '⌄' : '›'}`, 'next-lanes-parked-toggle', body, 'toggle-parked');
    fold.setAttribute('aria-expanded', String(ui.parkedOpen));
    if (ui.parkedOpen) {
      const parked = el(doc, 'div', 'next-lanes-parked-list', body);
      for (const card of model.parked) laneCard(doc, parked, card, deps);
    }
  }
  if (model.truncatedMore) el(doc, 'p', 'next-lanes-truncated', body).textContent = `+${model.truncatedMore} more lanes`;
  return home;
}

function stopLine(stop) {
  return {
    goalId: stop.goalId,
    goalClass: stop.goalClass,
    number: stop.number,
    position: stop.position,
    fraction: stop.goal.total ? stop.goal.done / stop.goal.total : 0,
    needsYou: stop.question,
  };
}

/** One item in hand under a lead goal, as the phone's `ItemRow`: title, age, stage and one sentence. Pressing it opens the item's page. */
function itemRow(doc, parent, member, row, stop, laneId) {
  const item = el(doc, 'article', `next-lanes-member next-lanes-member-${row.kind}`, parent);
  const mark = el(doc, 'span', `next-lanes-member-mark next-lanes-member-mark-${row.kind}`, item);
  mark.setAttribute('role', 'img');
  mark.setAttribute('aria-label', row.kind);
  const title = actionButton(doc, member.title || member.spec_id, member.title || member.spec_id, 'next-lanes-member-title', item, 'open-spec');
  title.dataset.laneId = laneId;
  title.dataset.specId = member.spec_id;
  title.dataset.specTitle = member.title || member.spec_id;
  if (stop.goalId) title.dataset.goalId = stop.goalId;
  title.dataset.goalTitle = stop.goal.title;
  const right = row.kind === 'done' ? readableDay(member.progress_at) : readableAge(member.progress_at);
  if (right) el(doc, 'span', 'next-lanes-member-age', item).textContent = right;
  const stage = readableItemStage(member);
  if (stage) el(doc, 'span', 'next-lanes-member-stage', item).textContent = stage;
  const sentence = readableSentence(member);
  if (sentence) el(doc, 'div', `next-lanes-member-line${row.kind === 'needs' || row.kind === 'blocked' ? ' attention' : ''}`, item).textContent = sentence;
  return item;
}

/** A lane's page: its goals as stops on one road. */
function drawLanePage(doc, body, model, ui, deps) {
  const road = el(doc, 'div', 'next-lanes-road next-lanes-stops', body);
  road.dataset.testid = 'next-lanes-road';
  const current = model.stops.filter(stop => stop.goalClass !== 'done');
  const finished = model.stops.filter(stop => stop.goalClass === 'done');
  function drawStop(stop, index, group) {
    const lead = model.leadIds.has(stop.goal.goal_id);
    const key = stop.isDefault ? 'default' : stop.goalId;
    const rail = stop.goalClass === 'done' ? 'solid' : stop.goalClass === 'working' ? 'live' : stop.goalClass === 'moving' ? 'open' : 'faint';
    const wrap = el(doc, 'div', `next-lanes-stop s-${stop.goalClass}${lead ? ' big' : ''}${stop.isDefault ? ' default' : ''}`, road);
    wrap.dataset.testid = `next-lanes-stop-${key}`;
    if (index !== group.length - 1 || stop.goalClass === 'working') {
      const trail = el(doc, 'span', `next-lanes-trail ${rail}`, wrap);
      trail.dataset.testid = `next-lanes-rail-${key}`;
      trail.dataset.kind = rail;
    }
    const open = actionButton(doc, stop.goal.title, null, 'next-lanes-stophead next-lanes-stop-open', wrap, 'open-goal');
    open.dataset.laneId = model.lane.lane_id;
    if (stop.goalId) open.dataset.goalId = stop.goalId;
    open.dataset.goalTitle = stop.goal.title;
    if (stop.isDefault) open.dataset.defaultGoal = 'true';
    const ringSize = lead ? 36 : 26;
    const node = el(doc, 'span', 'next-lanes-stopnode', open);
    node.appendChild(numRing(doc, stopLine(stop), ringSize));
    const title = el(doc, 'span', 'gt', open);
    title.textContent = stop.goal.title;
    if (stop.goal.total === 0) title.classList.add('empty');
    const word = stop.goal.parked_at ? { text: `Parked ${stop.goal.parked_at}` } : readableStopWord(stop, { expanded: lead, needsYou: stop.question });
    if (word) {
      const text = el(doc, 'span', `next-lanes-stop-word${word.tone ? ` ${word.tone}` : ''}`, open);
      text.dataset.testid = `next-lanes-stop-word-${key}`;
      text.textContent = word.text;
    }
    if (!lead) return;
    const bodyEl = el(doc, 'div', 'next-lanes-stopbody', wrap);
    if (stop.goal.total > 0) {
      const barline = el(doc, 'div', 'next-lanes-barline', bodyEl);
      deps.appendProgress(doc, barline, stop.progress || {
        done: stop.goal.done, total: stop.goal.total, blocked: 0, donePercent: stop.goal.done / stop.goal.total * 100, blockedPercent: 0, text: `${stop.goal.done}/${stop.goal.total}`,
      });
      const hours = readableHours(stop.goal.left_h);
      el(doc, 'span', 'next-lanes-barline-text', barline).textContent = `${stop.goal.done}/${stop.goal.total}${hours ? ` · ${hours}` : ''}`;
    }
    const ordered = model.items.get(stop) || [];
    const inHand = ordered.filter(row => ['needs', 'working', 'in_progress', 'blocked'].includes(row.kind));
    if (inHand.length) {
      const list = el(doc, 'div', 'next-lanes-hand', bodyEl);
      for (const row of inHand.slice(0, 3)) itemRow(doc, list, row.member, row, stop, model.lane.lane_id);
    }
    const next = ordered.filter(row => row.kind === 'next').length, later = ordered.filter(row => row.kind === 'later').length;
    const tail = [inHand.length > 3 && `+${inHand.length - 3} more`, next && `${next} next up`, later && `${later} later`].filter(Boolean).join(' · ');
    if (model.complete && tail) {
      const line = el(doc, 'span', 'next-lanes-tail', bodyEl);
      line.dataset.testid = `next-lanes-tail-${key}`;
      line.textContent = tail;
    }
  }
  current.forEach(drawStop);
  if (finished.length) {
    const label = `Finished goals · ${finished.length}`;
    const fold = actionButton(doc, label, `${label} ${ui.finishedGoalsOpen ? '⌄' : '›'}`, 'next-lanes-finished-toggle', road, 'toggle-finished-goals');
    fold.setAttribute('aria-expanded', String(ui.finishedGoalsOpen));
    if (ui.finishedGoalsOpen) finished.forEach(drawStop);
  }
  return road;
}

module.exports = { drawHome, drawLanePage, laneCard, numRing, projectGroup };
