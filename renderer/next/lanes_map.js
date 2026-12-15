'use strict';

const { lanesMapStates, mapSwing, projectDotAt } = require('../../pentacle-chat-core/src/services/lanesMap.ts');
const { readableAge } = require('../../pentacle-chat-core/src/services/readableLanes.ts');

// The lanes map of the lanes card: the phone's map (`lanesMapStates` and its two-circle plan, drawn here as DOM over one
// inline SVG), 440 wide whatever the card's width. A project opens in place; only the map is redrawn, for 460 ms.

const MAP_WIDTH = 440;
const MOVE_MS = 460;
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
  const nodes = [];
  const links = [];
  for (const id of new Set([...Object.keys(A), ...Object.keys(B)])) {
    const a = A[id], b = B[id];
    const source = a || (b && b.node.group ? A[b.node.group] : b), target = b || (a && a.node.group ? B[a.node.group] : a);
    if (!source || !target) continue;
    const start = !a && b ? atDot(source, id) : source, end = !b && a ? atDot(target, id) : target;
    const current = b || a, entry = current.node.entry, isProject = !!entry.project && !current.node.group;
    if (reduced && !b) continue;
    const point = mapSwing(start, end, t), size = current.ring === 'in' ? plan.size : OUTER_SIZE;
    const small = 9 / size;
    const opacity = isProject ? (!a ? clamp((t - 0.45) / 0.55) : !b ? clamp(1 - t / 0.45) : 1) : !b ? clamp((1 - t) / 0.12) : 1;
    const scale = !a ? mix(isProject ? 0.55 : small, 1, t) : !b ? mix(1, isProject ? 0.55 : small, isProject ? clamp(t / 0.45) : t) : 1;
    const label = !a ? clamp((t - (isProject ? 0.7 : 0.5)) / (isProject ? 0.3 : 0.5)) : !b ? clamp(1 - t / 0.3) : 1;
    if (opacity <= 0) continue;
    nodes.push({
      id, x: plan.cx + point.x, y: plan.cy + point.y, size, scale, opacity, label, ring: current.ring, entry, isProject,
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
      id, kind: entry.cls === 'working' ? 'working' : entry.cls === 'moving' ? 'moving' : 'quiet', outer, opacity: !a ? t : !b ? 1 - t : 1,
      from: outer ? { x: plan.cx + point.x - ux * (edge + 14), y: plan.cy + point.y - uy * (edge + 14) } : { x: plan.cx + ux * half, y: plan.cy + uy * half },
      to: outer ? { x: plan.cx + point.x - ux * edge, y: plan.cy + point.y - uy * edge } : { x: plan.cx + point.x - ux * half, y: plan.cy + point.y - uy * half },
    });
  }
  const arcs = [...new Set([from, to])].filter(Boolean).flatMap(id => {
    const opened = states.at[id], statePlan = states.plans[id];
    const points = opened ? (states.dots[id] || []).map(laneId => opened[laneId]).filter(Boolean) : [];
    if (!points.length || !statePlan) return [];
    const first = points[0], last = points[points.length - 1], r = Math.hypot(first.x, first.y);
    const a0 = Math.atan2(first.y, first.x) - (statePlan.size / 2 + 9) / r, a1 = Math.atan2(last.y, last.x) + (statePlan.size / 2 + 9) / r;
    const entering = id === to;
    const name = states.names[id];
    return [{
      id,
      d: `M ${plan.cx + r * Math.cos(a0)} ${plan.cy + r * Math.sin(a0)} A ${r} ${r} 0 ${Math.abs(a1 - a0) > Math.PI ? 1 : 0} 1 ${plan.cx + r * Math.cos(a1)} ${plan.cy + r * Math.sin(a1)}`,
      opacity: 0.7 * (entering ? clamp((t - 0.2) / 0.6) : clamp(1 - (t - 0.2) / 0.6)),
      name: name ? { title: name.title, x: plan.cx + name.x, y: plan.cy + name.y, opacity: entering ? clamp((t - 0.6) / 0.4) : clamp(1 - t / 0.4) } : null,
    }];
  });
  return { plan, nodes, links, arcs };
}

/** The line under a node's name: a busy node's time, a quiet inner project's or opened lane's class word, nothing else. */
function nodeWord(node, now) {
  const { entry } = node;
  if (node.ring === 'out') return '';
  if (isBusy(entry.cls)) {
    const age = readableAge(entry.stamp, now);
    return age ? `${age} ago` : '';
  }
  if (node.isProject || node.group) return entry.cls;
  return '';
}

function createLanesMap({ doc = globalThis.document, mark, reduced = () => false, now = () => Date.now(), onLane, onMore, schedule = fn => globalThis.requestAnimationFrame(fn), stamp = () => globalThis.performance.now() } = {}) {
  const root = el(doc, 'div', 'next-lanes-map');
  root.dataset.testid = 'next-lanes-map';
  root.dataset.open = '';
  let entries = [], states = null, width = MAP_WIDTH, open = '', from = '', to = '', t = 1, token = 0;

  const projectMark = (entry, size, on) => mark({ project: entry.project, entry, size, on });
  const laneMark = (entry, size, on) => mark({ lane: entry.lanes[0] && entry.lanes[0].source, entry, size, on });

  function draw() {
    if (!states) return;
    const frame = mapFrame(states, from, to, t, { reduced: reduced() });
    const { plan } = frame;
    root.style.width = `${width}px`;
    root.style.height = `${plan.height}px`;
    root.replaceChildren();
    const svg = svgEl(doc, 'svg', { class: 'next-lanes-links', 'aria-hidden': 'true', width, height: plan.height, viewBox: `0 0 ${width} ${plan.height}` }, root);
    svgEl(doc, 'circle', { class: 'orb', cx: plan.cx, cy: plan.cy, r: plan.radius }, svg);
    if (plan.outerRadius) svgEl(doc, 'circle', { class: 'orb outer', cx: plan.cx, cy: plan.cy, r: plan.outerRadius, 'data-testid': 'next-lanes-map-outer' }, svg);
    for (const arc of frame.arcs) svgEl(doc, 'path', { class: 'arc', d: arc.d, opacity: arc.opacity }, svg);
    for (const link of frame.links) {
      svgEl(doc, 'line', {
        class: `link ${link.kind}${link.kind === 'working' && !reduced() ? ' march' : ''}`, x1: link.from.x, y1: link.from.y, x2: link.to.x, y2: link.to.y,
        opacity: (link.kind === 'working' ? 1 : link.kind === 'moving' ? 0.5 : 0.22) * link.opacity,
      }, svg);
    }
    for (const arc of frame.arcs) {
      if (!arc.name) continue;
      const name = el(doc, 'span', 'next-lanes-arc', root);
      name.textContent = arc.name.title;
      name.style.cssText = `left:${arc.name.x}px;top:${arc.name.y}px;opacity:${arc.name.opacity}`;
    }
    const hub = el(doc, 'button', 'next-lanes-hub', root);
    hub.type = 'button';
    hub.dataset.testid = 'next-lanes-map-hub';
    hub.setAttribute('aria-label', 'Close project');
    hub.tabIndex = open ? 0 : -1;
    hub.style.cssText = `left:${plan.cx}px;top:${plan.cy}px;width:${plan.hub}px;height:${plan.hub}px`;
    hub.appendChild(lamp(doc, Math.round(plan.hub * 0.62)));
    for (const node of frame.nodes) drawNode(node, plan);
    for (const place of plan.outer || []) {
      if (place.kind !== 'more') continue;
      const chip = el(doc, 'button', `next-lanes-node rim next-lanes-more ${place.tone}`, root);
      chip.type = 'button';
      chip.dataset.more = place.ids.join(' ');
      chip.dataset.testid = `next-lanes-map-more-${place.tone}`;
      chip.setAttribute('aria-label', `${place.ids.length} more ${place.tone === 'busy' ? 'in progress' : 'quiet'}`);
      chip.textContent = `+${place.ids.length}`;
      chip.style.cssText = `left:${place.x}px;top:${place.y}px;width:${OUTER_SIZE}px;height:${OUTER_SIZE}px;opacity:${t}`;
    }
    root.dataset.open = t === 1 ? open : 'moving';
  }

  function drawNode(node, plan) {
    const { entry } = node, on = isBusy(entry.cls), inner = node.ring === 'in';
    const button = el(doc, 'button', `next-lanes-node${inner ? '' : ' rim'}${on ? ' on' : ''}${node.isProject ? ' proj' : ''}`, root);
    button.type = 'button';
    if (node.isProject) {
      button.dataset.proj = node.id;
      button.dataset.testid = `next-lanes-map-project-${node.id}`;
      button.setAttribute('aria-label', `${entry.title}, project, ${entry.lanes.length} ${entry.lanes.length === 1 ? 'lane' : 'lanes'}`);
    } else {
      button.dataset.lane = node.id;
      button.dataset.testid = `next-lanes-map-lane-${node.id}`;
      if (open && node.group !== open) button.dataset.mapout = '';
      button.setAttribute('aria-label', entry.title);
    }
    button.style.cssText = `left:${node.x}px;top:${node.y}px;opacity:${node.opacity};transform:translate(-50%,-50%) scale(${node.scale})`;
    const ring = el(doc, 'span', 'next-lanes-ring', button);
    ring.style.cssText = `width:${node.size}px;height:${node.size}px`;
    ring.appendChild(node.isProject ? projectMark(entry, node.size, on) : laneMark(entry, node.size, on));
    if (node.isProject && !node.hideDots) {
      const halo = svgEl(doc, 'svg', { class: 'halo', 'aria-hidden': 'true', width: node.size + 14, height: node.size + 14, viewBox: `0 0 ${node.size + 14} ${node.size + 14}` }, ring);
      svgEl(doc, 'circle', { cx: (node.size + 14) / 2, cy: (node.size + 14) / 2, r: (node.size + 14) / 2 - 0.5, fill: 'none', stroke: 'currentColor', 'stroke-dasharray': '1.5 3.5' }, halo);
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
      q.setAttribute('aria-label', 'Needs you');
      q.dataset.testid = `next-lanes-map-needs-you-${node.id}`;
      q.textContent = '?';
    }
    const label = el(doc, 'span', 'next-lanes-lbl', button);
    label.style.opacity = String(node.label);
    el(doc, 'strong', '', label).textContent = entry.title;
    const word = nodeWord(node, now());
    if (word) el(doc, 'span', 'age', label).textContent = word;
  }

  function settle() {
    token += 1;
    from = to;
    t = 1;
  }

  /** Move to project `next` ('' closes), as the phone does: the project being left is where the move starts from. */
  function move(next) {
    if (!states || next === open || (next && !states.plans[next])) return;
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
  }

  root.addEventListener('click', event => {
    const target = event.target && event.target.closest ? event.target : null;
    if (!target) return;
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
    destroy() { token += 1; root.replaceChildren(); },
  };
}

module.exports = { MAP_WIDTH, MOVE_MS, createLanesMap, mapFrame, nodeWord };
