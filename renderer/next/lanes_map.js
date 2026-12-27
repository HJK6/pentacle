'use strict';

const { lanesMapStates, mapSwing, projectConnector, projectDotAt } = require('../../pentacle-chat-core/src/services/lanesMap.ts');
const { readableAge, readableLastActivity } = require('../../pentacle-chat-core/src/services/readableLanes.ts');

// The lanes map of the lanes card: the phone's map (`lanesMapStates` and its two-circle plan, drawn here as DOM over one
// inline SVG), 440 wide whatever the card's width. A project opens in place; only the map is redrawn, for 460 ms.

const MAP_WIDTH = 440;
const MOVE_MS = 460;
const FINISH_MARGIN_MS = 120;
const SVG_NS = 'http://www.w3.org/2000/svg';
const OUTER_SIZE = 40;
const LAMP_PATH = 'M4 26 C9 29 13 30 18 30.5 C28 31 40 31 46 30.5 C50.5 31.5 51.5 35.5 48 38.5 C44 42.5 36 44.5 30 44.5 C22 44.5 14 41.5 11 37.5 C8 33.5 6 30 4 26 Z M25.5 30.5 C25.5 23 38.5 23 38.5 30.5 M29.5 23.4 C29.5 21.4 34.5 21.4 34.5 23.4 M47 31 C57 29 59.5 39.5 51 41.5 C48.3 42.1 47.7 39.8 49.6 38.8 M30 44.5 L29.2 49 M34 44.5 L34.8 49 M26 51.5 C27 49 37 49 38 51.5';

const clamp = (value, lo = 0, hi = 1) => Math.max(lo, Math.min(hi, value));
const mix = (a, b, t) => a + (b - a) * t;
const easeOut = t => 1 - Math.pow(1 - t, 3);
const isBusy = cls => cls === 'working' || cls === 'moving';

function el(doc, tag, className, parent) {
  const node = doc.createElement(tag);
  if (className) node.className = className;
  if (parent) parent.appendChild(node);
  return node;
}

function svgEl(doc, tag, attrs, parent) {
  const node = doc.createElementNS(SVG_NS, tag);
  for (const [key, value] of Object.entries(attrs || {})) node.setAttribute(key, String(value));
  if (parent) parent.appendChild(node);
  return node;
}

/** The hub: the lamp, the assistant's mark. */
function lamp(doc, size) {
  const svg = svgEl(doc, 'svg', {
    'aria-hidden': 'true', width: size, height: size, viewBox: '0 0 64 64', fill: 'none', stroke: 'currentColor',
    'stroke-width': 2.4, 'stroke-linecap': 'round', 'stroke-linejoin': 'round',
  });
  svgEl(doc, 'path', { d: LAMP_PATH }, svg);
  svgEl(doc, 'circle', { cx: 32, cy: 18.4, r: 2.6, fill: 'currentColor', stroke: 'none' }, svg);
  return svg;
}

/**
 * Everything on the map at one moment between two of its states (`from` and `to`: '' for closed, a project id for that
 * project open), as plain data. This is the phone's `ProjectsMap` frame, so a test can set it beside the shared plan.
 */
function mapFrame(states, from, to, t, { reduced = false } = {}) {
  const A = states.at[from] || states.at[''], B = states.at[to] || states.at[''];
  const plan = states.plans[to] || states.plans[''];
  const atDot = (place, laneId) => {
    const ids = states.dots[place.node.id], index = ids ? ids.indexOf(laneId) : -1;
    return index >= 0 ? projectDotAt(place, place.ring === 'in' ? plan.size : OUTER_SIZE, index, ids.length) : place;
  };
  // An outer place an opened inner project's names would cover steps back: it fades where it stands, at its own size, and a
  // place that returns fades in at its place in the new state. A place absent at one end counts as it is at the other, so one
  // stepped back and then folded stays hidden. While it is stepped back it cannot be pressed or focused.
  const backA = new Set((states.back && states.back[from]) || []), backB = new Set((states.back && states.back[to]) || []);
  const hiddenA = id => backA.has(id) || (!A[id] && backB.has(id)), hiddenB = id => backB.has(id) || (!B[id] && backA.has(id));
  const positions = new Map();
  const nodes = [];
  const links = [];
  for (const id of new Set([...Object.keys(A), ...Object.keys(B)])) {
    const a = A[id], b = B[id];
    const source = a || (b && b.node.group ? A[b.node.group] : b), target = b || (a && a.node.group ? B[a.node.group] : a);
    if (!source || !target || (hiddenA(id) && hiddenB(id))) continue;
    const back = hiddenB(id), still = hiddenA(id) !== back ? (back ? source : target) : null;
    const start = still || (!a && b ? atDot(source, id) : source), end = still || (!b && a ? atDot(target, id) : target);
    const current = b || a, entry = current.node.entry, isProject = !!entry.project && !current.node.group;
    if (reduced && (!b || back)) continue;
    const point = mapSwing(start, end, t), size = current.ring === 'in' ? plan.size : OUTER_SIZE;
    const small = 9 / size, shown = still ? (back ? 1 - t : t) : null;
    const opacity = still ? shown : isProject ? (!a ? clamp((t - 0.45) / 0.55) : !b ? clamp(1 - t / 0.45) : 1) : !b ? clamp((1 - t) / 0.12) : 1;
    const scale = still ? 1 : !a ? mix(isProject ? 0.55 : small, 1, t) : !b ? mix(1, isProject ? 0.55 : small, isProject ? clamp(t / 0.45) : t) : 1;
    const label = still ? 1 : !a ? clamp((t - (isProject ? 0.7 : 0.5)) / (isProject ? 0.3 : 0.5)) : !b ? clamp(1 - t / 0.3) : 1;
    if (opacity <= 0) continue;
    positions.set(id, point);
    nodes.push({
      id, x: plan.cx + point.x, y: plan.cy + point.y, size, scale, opacity, label, ring: current.ring, entry, isProject, back, going: !b,
      group: current.node.group || null, dots: isProject ? states.dots[id] || [] : null, place: current,
      hideDots: isProject && ((!!a && !b) || (!a && !!b && t < 1)),
    });
    if (!b && (reduced || t >= 1)) continue;
    if (current.ring === 'out' && entry.cls !== 'working') continue;
    const distance = Math.hypot(point.x, point.y);
    if (!distance) continue;
    const ux = point.x / distance, uy = point.y / distance, half = plan.size / 2, outer = current.ring === 'out';
    const edge = OUTER_SIZE / 2 + (entry.project ? 11 : 2);
    links.push({
      id, kind: entry.cls === 'working' ? 'working' : entry.cls === 'moving' ? 'moving' : 'quiet', outer, opacity: still ? shown : !a ? t : !b ? 1 - t : 1,
      from: outer ? { x: plan.cx + point.x - ux * (edge + 14), y: plan.cy + point.y - uy * (edge + 14) } : { x: plan.cx + ux * half, y: plan.cy + uy * half },
      to: outer ? { x: plan.cx + point.x - ux * edge, y: plan.cy + point.y - uy * edge } : { x: plan.cx + point.x - ux * half, y: plan.cy + point.y - uy * half },
    });
  }
  // An open project's line and its name are drawn apart, as on the phone: a project with no line still has its name (F1).
  const opened = [...new Set([from, to])].filter(Boolean);
  const arcs = opened.flatMap(id => {
    const d = projectConnector(states.dots[id] || [], positions, plan.cx, plan.cy);
    const entering = id === to;
    return d ? [{ id, d, opacity: 0.7 * (entering ? clamp((t - 0.2) / 0.6) : clamp(1 - (t - 0.2) / 0.6)) }] : [];
  });
  const names = opened.flatMap(id => {
    const name = states.names[id];
    const entering = id === to;
    return name ? [{ id, title: name.title, x: plan.cx + name.x, y: plan.cy + name.y, opacity: entering ? clamp((t - 0.6) / 0.4) : clamp(1 - t / 0.4) }] : [];
  });
  // +N is a place like any other, named in back as +busy or +quiet. Shown in both states it stands at its place in the new
  // state; shown in one only (stepped back, or not in that state's plan) it fades in or out at that state's place. While it goes
  // it cannot be pressed or focused.
  const chipsOf = key => new Map(((states.plans[key] || states.plans['']).outer || []).filter(place => place.kind === 'more').map(place => [`+${place.tone}`, place]));
  const chipsA = chipsOf(from), chipsB = chipsOf(to);
  const chips = [...new Set([...chipsB.keys(), ...chipsA.keys()])].flatMap(id => {
    const a = chipsA.get(id), b = chipsB.get(id);
    const shownA = !!a && !backA.has(id), shownB = !!b && !backB.has(id);
    // As the phone: one that goes stays where it was and keeps its count; otherwise the end's place (F0).
    const place = shownB ? b : a || b;
    if ((!shownA && !shownB) || (reduced && !shownB)) return [];
    const opacity = shownA && shownB ? 1 : shownB ? t : 1 - t;
    return opacity > 0 ? [{ tone: place.tone, ids: place.ids, x: place.x, y: place.y, opacity, back: !shownB }] : [];
  });
  return { plan, nodes, links, arcs, names, chips };
}

/**
 * The line under a node's name: a busy node's time, a quiet inner project's or opened lane's class word, nothing else. A
 * lane of an opened project shows its own time, not its project's.
 */
function nodeWord(node, now) {
  const { entry } = node;
  if (node.ring === 'out') return '';
  if (isBusy(entry.cls)) {
    const member = node.group && entry.lanes[0];
    // As the shared plan reads a lane's stamp: the one it was given, else its last activity.
    const age = readableAge(member ? (member.stamp === undefined ? readableLastActivity(member.lane, member.cls) : member.stamp) : entry.stamp, now);
    return age ? `${age} ago` : '';
  }
  if (node.isProject || node.group) return entry.cls;
  return '';
}

function createLanesMap({ doc = globalThis.document, mark, reduced = () => false, now = () => Date.now(), onLane, onMore, schedule = fn => globalThis.requestAnimationFrame(fn), stamp = () => globalThis.performance.now(), timers = globalThis } = {}) {
  const root = el(doc, 'div', 'next-lanes-map');
  root.dataset.testid = 'next-lanes-map';
  root.dataset.open = '';
  let entries = [], states = null, width = MAP_WIDTH, open = '', from = '', to = '', t = 1, token = 0, finish = null;

  // A mark on the map is the phone's map mark: `ring` says which circle, and a quiet one is a hairline round its icon.
  const projectMark = (entry, size, on, ring) => mark({ project: entry.project, entry, size, on, ring, quiet: !on });
  const laneMark = (entry, size, on, ring) => mark({ lane: entry.lanes[0] && entry.lanes[0].source, entry, size, on, ring, quiet: !on });

  // Replacing a button between pointerdown and pointerup loses the browser's click.
  // Keep unchanged buttons and their hit targets attached, in the new frame's order.
  function paint(layer) {
    const key = ({ dataset }) => dataset.lane != null ? `lane:${dataset.lane}`
      : dataset.proj != null ? `project:${dataset.proj}` : `more:${dataset.more}`;
    const buttons = new Map([...layer.querySelectorAll('button')].map(button => [key(button), button]));
    const retained = new Map();
    for (const child of [...root.children]) {
      const next = child.localName === 'button' && buttons.get(key(child));
      // A minute can turn during a move. Refresh both readings in place so a
      // stationary button stays pressed even when its age changes.
      if (next && child.getAttribute('aria-label') !== next.getAttribute('aria-label')) {
        const age = child.querySelector('.age'), updated = next.querySelector('.age');
        if (age && updated) {
          age.firstChild.data = updated.textContent;
          child.setAttribute('aria-label', next.getAttribute('aria-label'));
        }
      }
      if (next && child.isEqualNode(next)) retained.set(next, child);
      else child.remove();
    }
    let cursor = root.firstChild;
    for (const part of [...layer.children]) {
      const child = retained.get(part) || part;
      if (child === cursor) cursor = cursor.nextSibling;
      else root.insertBefore(child, cursor);
    }
  }

  function draw() {
    if (!states) return;
    const frame = mapFrame(states, from, to, t, { reduced: reduced() });
    const { plan } = frame;
    root.style.width = `${width}px`;
    root.style.height = `${plan.height}px`;
    const layer = doc.createDocumentFragment();
    const svg = svgEl(doc, 'svg', { class: 'next-lanes-links', 'aria-hidden': 'true', width, height: plan.height, viewBox: `0 0 ${width} ${plan.height}` }, layer);
    svgEl(doc, 'circle', { class: 'orb', cx: plan.cx, cy: plan.cy, r: plan.radius }, svg);
    if (plan.outerRadius) svgEl(doc, 'circle', { class: 'orb outer', cx: plan.cx, cy: plan.cy, r: plan.outerRadius, 'data-testid': 'next-lanes-map-outer' }, svg);
    // The single ring of a fleet with no projects has a faint ellipse round it, as on the phone.
    else if (!entries.some(entry => entry.project)) svgEl(doc, 'ellipse', { class: 'orb ellipse', cx: plan.cx, cy: plan.cy, rx: 158, ry: 164, 'data-testid': 'next-lanes-map-ellipse' }, svg);
    for (const arc of frame.arcs) svgEl(doc, 'path', { class: 'arc', d: arc.d, opacity: arc.opacity }, svg);
    for (const link of frame.links) {
      svgEl(doc, 'line', {
        // The dashes belong to a working link; only their drift stops under reduced motion.
        class: `link ${link.kind}${link.kind === 'working' && !reduced() ? ' march' : ''}`, x1: link.from.x, y1: link.from.y, x2: link.to.x, y2: link.to.y,
        opacity: (link.kind === 'working' ? 1 : link.kind === 'moving' ? 0.5 : 0.22) * link.opacity,
      }, svg);
    }
    for (const item of frame.names) {
      const name = el(doc, 'span', 'next-lanes-arc', layer);
      name.textContent = item.title;
      name.style.cssText = `left:${item.x}px;top:${item.y}px;opacity:${item.opacity}`;
    }
    const hub = el(doc, 'button', 'next-lanes-hub', layer);
    hub.type = 'button';
    hub.dataset.testid = 'next-lanes-map-hub';
    hub.setAttribute('aria-label', 'Close project');
    hub.tabIndex = open ? 0 : -1;
    hub.style.cssText = `left:${plan.cx}px;top:${plan.cy}px;width:${plan.hub}px;height:${plan.hub}px`;
    hub.appendChild(lamp(doc, Math.round(plan.hub * 0.6)));
    for (const node of frame.nodes) drawNode(node, plan, layer);
    for (const place of frame.chips) {
      const chip = el(doc, 'button', `next-lanes-node rim next-lanes-more ${place.tone}`, layer);
      chip.type = 'button';
      chip.dataset.more = place.ids.join(' ');
      chip.dataset.testid = `next-lanes-map-more-${place.tone}`;
      chip.setAttribute('aria-label', `${place.ids.length} more lanes`);
      chip.textContent = `+${place.ids.length}`;
      chip.style.cssText = `left:${place.x}px;top:${place.y}px;width:${OUTER_SIZE}px;height:${OUTER_SIZE}px;opacity:${place.opacity}`;
      if (place.back) stepBack(chip);
    }
    paint(layer);
    root.dataset.open = t === 1 ? open : 'moving';
  }

  /** A place that steps back or leaves is still drawn while it fades, but cannot be pressed, focused or read out. */
  function stepBack(button) {
    button.disabled = true;
    button.tabIndex = -1;
    button.dataset.back = '';
    button.setAttribute('aria-hidden', 'true');
  }

  function drawNode(node, plan, layer) {
    const { entry } = node, on = isBusy(entry.cls), inner = node.ring === 'in';
    const button = el(doc, 'button', `next-lanes-node${inner ? '' : ' rim'}${on ? ' on' : ''}${node.isProject ? ' proj' : ''}${node.size === 52 ? ' big' : ''}`, layer);
    const word = nodeWord(node, now());
    // The needs-you mark is spoken in the place's name, which replaces its children's (F8).
    const asks = entry.question && on ? ', Needs you' : '';
    button.type = 'button';
    if (node.isProject) {
      button.dataset.proj = node.id;
      button.dataset.testid = `next-lanes-map-project-${node.id}`;
      button.setAttribute('aria-label', `${entry.title}, project, ${entry.lanes.length} ${entry.lanes.length === 1 ? 'lane' : 'lanes'}${asks}`);
    } else {
      button.dataset.lane = node.id;
      button.dataset.testid = `next-lanes-map-lane-${node.id}`;
      if (open && node.group !== open) button.dataset.mapout = '';
      // An inner lane is spoken with the word under its name, an outer one by its name alone.
      button.setAttribute('aria-label', `${inner && word ? `${entry.title}, ${word}` : entry.title}${asks}`);
    }
    button.style.cssText = `left:${node.x}px;top:${node.y}px;opacity:${node.opacity};transform:translate(-50%,-50%) scale(${node.scale})`;
    if (node.back || node.going) stepBack(button);
    const ring = el(doc, 'span', 'next-lanes-ring', button);
    ring.style.cssText = `width:${node.size}px;height:${node.size}px`;
    ring.appendChild(node.isProject ? projectMark(entry, node.size, on, inner ? 'inner' : 'outer') : laneMark(entry, node.size, on, inner ? 'inner' : 'outer'));
    // A project's dotted round stays while it opens or closes; only its dots are hidden then.
    if (node.isProject) {
      const box = node.size + 18;
      const halo = svgEl(doc, 'svg', { class: 'halo', 'aria-hidden': 'true', width: box, height: box, viewBox: `0 0 ${box} ${box}` }, ring);
      svgEl(doc, 'circle', { cx: box / 2, cy: box / 2, r: node.size / 2 + 7, fill: 'none', stroke: 'currentColor', 'stroke-dasharray': '1.5 3.5' }, halo);
    }
    if (node.isProject && !node.hideDots) {
      const hubPoint = { x: node.x - plan.cx, y: node.y - plan.cy };
      node.dots.forEach((id, index) => {
        const member = entry.lanes.find(item => item.lane.lane_id === id);
        if (!member) return;
        const pos = projectDotAt(hubPoint, node.size, index, node.dots.length);
        const dot = el(doc, 'i', `next-lanes-sat ${isBusy(member.cls) ? 'busy' : 'quiet'}${member.cls === 'working' ? ' live' : ''}${member.question ? ' q' : ''}`, ring);
        dot.dataset.testid = `next-lanes-map-dot-${id}`;
        dot.dataset.kind = member.question ? 'needs-you' : member.cls;
        dot.style.cssText = `left:${node.size / 2 + pos.x - hubPoint.x}px;top:${node.size / 2 + pos.y - hubPoint.y}px`;
      });
    }
    if (entry.question && on) {
      const q = el(doc, 'i', 'next-lanes-q', ring);
      q.setAttribute('aria-hidden', 'true');
      q.dataset.testid = `next-lanes-map-needs-you-${node.id}`;
      q.textContent = '?';
    }
    const label = el(doc, 'span', 'next-lanes-lbl', button);
    label.style.opacity = String(node.label);
    // The name's ground is on the inner span, so it is drawn line by line.
    el(doc, 'span', '', el(doc, 'strong', '', label)).textContent = entry.title;
    if (word) el(doc, 'span', `age${entry.cls === 'working' ? ' working' : ''}`, label).textContent = word;
  }

  function settle() {
    token += 1;
    from = to;
    t = 1;
    if (finish !== null) { timers.clearTimeout(finish); finish = null; }
  }

  /** Move to project `next` ('' closes), as the phone does: the project being left is where the move starts from. */
  function move(next) {
    if (!states || next === open || (next && !states.plans[next])) return;
    if (finish !== null) { timers.clearTimeout(finish); finish = null; }
    token += 1;
    const mine = token;
    from = to; to = next; open = next; t = 0;
    if (reduced()) { settle(); draw(); return; }
    const t0 = stamp();
    const step = at => {
      if (mine !== token) return;
      const progress = clamp((at - t0) / MOVE_MS);
      if (progress >= 1) { settle(); draw(); return; }
      t = easeOut(progress);
      draw();
      schedule(step);
    };
    draw();
    schedule(step);
    // The move ends on its own clock too, so a frame that never comes cannot leave it half done (F5).
    finish = timers.setTimeout(() => { if (mine !== token) return; finish = null; settle(); draw(); }, MOVE_MS + FINISH_MARGIN_MS);
    if (finish && typeof finish.unref === 'function') finish.unref();
  }

  root.addEventListener('click', event => {
    const target = event.target && event.target.closest ? event.target : null;
    if (!target || target.closest('[data-back]')) return;
    const more = target.closest('[data-more]');
    if (more) { if (onMore) onMore(more.dataset.more.split(' ')); return; }
    const project = target.closest('[data-proj]');
    if (project) { move(project.dataset.proj === open ? '' : project.dataset.proj); return; }
    const lane = target.closest('[data-lane]');
    if (lane) {
      if (open && lane.dataset.mapout !== undefined) move('');
      if (onLane) onLane(lane.dataset.lane, event, lane.querySelector('.next-lanes-ring') || lane);
      return;
    }
    if (open) move('');
  });

  return {
    el: root,
    get open() { return open; },
    get states() { return states; },
    get width() { return width; },
    /** New entries: replans the map and keeps the open project when it still exists. */
    update(nextEntries, nextWidth = MAP_WIDTH) {
      entries = nextEntries;
      width = nextWidth;
      states = lanesMapStates(entries, width);
      if (open && !states.plans[open]) open = '';
      settle();
      to = open; from = open;
      draw();
    },
    move,
    close() { move(''); },
    reset() { open = ''; from = ''; to = ''; settle(); draw(); },
    entries() { return entries; },
    destroy() { settle(); root.replaceChildren(); },
  };
}

module.exports = { MAP_WIDTH, MOVE_MS, createLanesMap, mapFrame, nodeWord };
