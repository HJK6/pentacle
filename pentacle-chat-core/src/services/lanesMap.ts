export type MapPoint = { x: number; y: number };
export type MapLink = { from: MapPoint; to: MapPoint };
/** Left, top, right, bottom. */
export type MapBox = [number, number, number, number];
export const MAP_HEIGHT = 404;
const CENTRE_Y = 190;

const links = (cx: number, cy: number, points: MapPoint[], hub: number, size: number): MapLink[] => points.map(point => {
  const d = Math.hypot(point.x - cx, point.y - cy), ux = (point.x - cx) / d, uy = (point.y - cy) / d;
  return { from: { x: cx + ux * hub / 2, y: cy + uy * hub / 2 }, to: { x: point.x - ux * size / 2, y: point.y - uy * size / 2 } };
});
const around = (count: number, radius: number, cx: number, cy: number) => Array.from({ length: count }, (_, i): MapPoint => {
  const angle = -Math.PI / 2 + (2 * Math.PI * i) / count;
  return { x: cx + radius * Math.cos(angle), y: cy + radius * Math.sin(angle) };
});

/**
 * The approved single-ring map: up to six busy lanes and nothing else, 52 point rings on a 108 point circle.
 * The hub is the size of an inner ring; links run edge to edge.
 */
export function mapLayout(innerCount: number, width: number) {
  const radius = 108, size = 52, hub = size, cx = width / 2, cy = CENTRE_Y;
  const inner = around(innerCount, radius, cx, cy);
  return { cx, cy, radius, size, hub, height: MAP_HEIGHT, inner, links: links(cx, cy, inner, hub, size) };
}

export type MapName = { id: string; title: string };
export type OuterNode =
  | { kind: 'lane'; id: string; busy: boolean; x: number; y: number; box: MapBox }
  | { kind: 'more'; tone: 'busy' | 'quiet'; ids: string[]; x: number; y: number; box: MapBox };

/* Name boxes are estimated before drawing, with the constants of the approved mock (revision 9a8affba, nodeBox and ringBox). */
export const INNER = { size: 46, cw: 6.6, max: 98, lh: 14, gap: 4, mono: 12 };
export const OUTER = { size: 40, cw: 6, max: 78, per: 12, lh: 13, gap: 3, lines: 2 };
/** A name wraps at spaces; a word longer than a line keeps its own line. */
export function wrapName(title: string, per: number): string[] {
  return title.split(' ').reduce((lines, word) => {
    const last = lines[lines.length - 1];
    if (last && `${last} ${word}`.length > per) lines.push(word); else lines[lines.length - 1] = last ? `${last} ${word}` : word;
    return lines;
  }, ['']);
}
/** An inner lane's ring, wrapped name and age line, centred on the ring. The box is the full name width when it may still fit on one line. */
export function innerBox(x: number, y: number, title: string): MapBox {
  const s = INNER, lines = wrapName(title, Math.floor((s.max - 10) / s.cw));
  const w = Math.min(s.max, 12 + s.cw * (title.length * 5.6 > s.max - 10 ? Math.max(...lines.map(l => l.length)) : title.length));
  const half = Math.max(w, s.size) / 2;
  return [x - half, y - s.size / 2, x + half, y + s.size / 2 + s.gap + lines.length * s.lh + s.mono];
}
/** An outer lane's ring with at most two lines of name under it; a +N is the ring alone. */
export function outerBox(x: number, y: number, title?: string): MapBox {
  const s = OUTER, r = s.size / 2;
  if (title === undefined) return [x - r, y - r, x + r, y + r];
  const lines = wrapName(title, s.per).slice(0, s.lines);
  const half = Math.max(r, Math.min(s.max, 10 + s.cw * (title.length * 5 > s.max - 8 ? Math.max(...lines.map(l => l.length)) : title.length)) / 2);
  return [x - half, y - r, x + half, y + r + s.gap + lines.length * s.lh];
}
const MAX_PLACES = 18, MAX_RING = 20;
/* The mock steps the radius by 2 and the start angle by 2 degrees. Even with the caches below that search takes about 0.1 s in the
   phone's JS engine for 30 busy and 40 quiet lanes, so the steps are coarser, as the spec allows: radius by 4, start angle by half
   a place (about 8 ms in the simulator). On a 440 point phone this rarely shows one lane fewer than the mock. */
const RADIUS_STEP = 4, TURNS = 2;

/**
 * The two-circle map. Inner lanes sit on a ring of 46 point rings round the hub; every other lane goes on one outer circle
 * with the hub as its centre, as many as fit with their names, and the rest fold into +N. Coordinates are absolute in a map
 * exactly `width` wide. Ported from `mapPlan` of the approved mock, with coarser search steps.
 *
 * The circle has K evenly spaced places and uses n of them. Busy outer lanes take the free places nearest 12 and 6 o'clock;
 * quiet lanes then go round from the first place, skipping any place that is taken or where a box would come closer than 5
 * to an inner box, 3 to another outer box or 3 to the screen edge. Search, first success wins: n from min(all, 18) down;
 * K from n to min(n + 4, 20); radius from 150 up by 4 to min(200, width / 2 - 26); start angle 0, then half a place;
 * clockwise, then counter-clockwise. Quiet lanes fold into a muted +N; busy lanes fold only when they alone
 * fill the circle, into a green +N, with the muted +N for every quiet lane beside it.
 */
export function ringedMapLayout(innerLanes: MapName[], extra: MapName[], quiet: MapName[], width: number) {
  const s = INNER, count = innerLanes.length, radius = count <= 4 ? 94 : count === 5 ? 96 : 98;
  // Relative to the hub until the height is known.
  const rel = around(count, radius, 0, 0), boxes = rel.map((p, i) => innerBox(p.x, p.y, innerLanes[i].title));
  const top = Math.min(-s.size / 2, ...boxes.map(b => b[1])), bottom = Math.max(s.size / 2, ...boxes.map(b => b[3]));
  const edge = width / 2 - 3;

  // Each box is fixed relative to its ring centre, so it is measured once: half width and depth under the centre.
  // The search below runs thousands of tries, so it works on flat number arrays and allocates nothing per try.
  const r0 = OUTER.size / 2, E = extra.length, Q = quiet.length, BUSY_CHIP = E + Q, QUIET_CHIP = E + Q + 1;
  const half = new Float64Array(E + Q + 2), below = new Float64Array(E + Q + 2);
  [...extra, ...quiet, undefined, undefined].forEach((l, i) => { const b = outerBox(0, 0, l?.title); half[i] = b[2]; below[i] = b[3]; });
  const fixed = Float64Array.from(boxes.flat()), px = new Float64Array(MAX_RING), py = new Float64Array(MAX_RING);
  const at = new Int32Array(MAX_RING);
  // Two outer boxes can only touch when their centres are closer than the largest box allows; places further round the ring
  // than `reach` never do, so a check looks only at the nearby places.
  const span = Math.hypot(2 * Math.max(...half) + 3, Math.max(...below) + r0 + 3);
  let ring = 0, reach = 0;
  /** Item at place i: inside the edge, clear of inner boxes by 5 and of placed outer boxes by 3. */
  const put = (item: number, i: number) => {
    const x = px[i], y = py[i], l = x - half[item], r = x + half[item], t = y - r0, b = y + below[item];
    if (l < -edge || r > edge) return false;
    for (let f = 0; f < fixed.length; f += 4) if (l < fixed[f + 2] + 5 && fixed[f] < r + 5 && t < fixed[f + 3] + 5 && fixed[f + 1] < b + 5) return false;
    for (let d = -reach; d <= reach; d++) {
      const j = (i + d + ring) % ring, q = at[j];
      if (!d || q < 0) continue;
      const qx = px[j], qy = py[j];
      if (l < qx + half[q] + 3 && qx - half[q] < r + 3 && t < qy + below[q] + 3 && qy - r0 < b + 3) return false;
    }
    at[i] = item;
    return true;
  };
  type Try = { busyShown: number; quietShown: number };
  // On one ring, where the busy lanes go does not depend on n, and neither do the places of the first quiet lanes while every
  // busy lane is shown: each lane takes the first free place that fits given the lanes before it. So both are found once per
  // ring, for as many lanes as fit, and each n that tries the same ring reuses them.
  const busyCache = new Map<number, number[]>(), quietCache = new Map<number, number[]>();
  const units = new Map<number, { sin: Float64Array; cos: Float64Array; order: number[] }>();
  const occupy = (seats: number[], upto: number, first: number) => { for (let e = 0; e < upto; e++) at[seats[e]] = first + e; };
  /** One try: n lanes and +N on `places` evenly spaced places at radius ro, starting at turn, going round in dir. */
  const busyFor = (n: number) => E + Q <= n || E <= n - 1 ? E : n - 1 - (Q > 0 ? 1 : 0);
  const seat = (n: number, places: number, ro: number, turn: number, dir: number, key: number, turnKey: number): Try | null => {
    const all = E + Q <= n, quietChip = !all && Q > 0, busyShown = busyFor(n);
    if (busyShown < 0) return null;
    const busyChip = busyShown < E, quietShown = all ? Q : busyChip ? 0 : n - 1 - E;
    let busySeats = busyCache.get(key), quietSeats = quietCache.get(key);
    if ((busySeats && busySeats.length < busyShown) || (quietSeats && quietSeats.length < quietShown)) return null;
    ring = places; reach = 1;
    while (reach < places / 2 && 2 * ro * Math.sin(Math.PI * reach / places) < span) reach++;
    reach = Math.min(reach, Math.floor(places / 2));
    // Directions and the nearest-to-12-and-6 order depend only on the places, not the radius, so each set is worked out once.
    let unit = units.get(turnKey);
    if (!unit) {
      const sin = new Float64Array(places), cos = new Float64Array(places), lean = new Float64Array(places), order = Array.from({ length: places }, (_, i) => i);
      for (let i = 0; i < places; i++) {
        const a = (720 + dir * (turn + i * 360 / places)) % 360, t = a * Math.PI / 180;
        sin[i] = Math.sin(t); cos[i] = Math.cos(t); lean[i] = Math.min(a, Math.abs(180 - a), 360 - a);
      }
      // Stable: equally near places keep their order round the circle.
      order.sort((a, b) => lean[a] - lean[b] || a - b);
      units.set(turnKey, unit = { sin, cos, order });
    }
    for (let i = 0; i < places; i++) { px[i] = ro * unit.sin[i]; py[i] = -ro * unit.cos[i]; at[i] = -1; }
    if (E && !busySeats) {
      // Busy lanes take the free places nearest 12 and 6 o'clock first.
      const order = unit.order;
      busySeats = [];
      // No n that tries this ring shows more busy lanes than the largest n it serves.
      for (let e = 0, most = busyFor(Math.min(places, MAX_PLACES, E + Q)); e < most; e++) {
        let ok = false;
        for (let k = 0; k < places && !ok; k++) if (at[order[k]] < 0 && put(e, order[k])) { ok = true; busySeats.push(order[k]); }
        if (!ok) break;
      }
      busyCache.set(key, busySeats);
      for (let i = 0; i < places; i++) at[i] = -1;
      if (busySeats.length < busyShown) return null;
    }
    occupy(busySeats ?? [], busyShown, 0);
    let i = 0;
    if (quietShown) {
      // Here every busy lane is shown. Quiet lanes go round in order from the first place.
      if (!quietSeats) {
        quietSeats = [];
        for (let j = 0, p = 0; j < Q; j++, p++) {
          while (p < places && (at[p] >= 0 || !put(E + j, p))) p++;
          if (p >= places) break;
          quietSeats.push(p);
        }
        quietCache.set(key, quietSeats);
        for (const p of quietSeats) at[p] = -1;
        if (quietSeats.length < quietShown) return null;
      }
      occupy(quietSeats, quietShown, E);
      i = quietSeats[quietShown - 1] + 1;
    }
    // +N goes on the next free places that fit.
    const chips = (busyChip ? [BUSY_CHIP] : []).concat(quietChip ? [QUIET_CHIP] : []);
    for (const item of chips) {
      while (i < places && (at[i] >= 0 || !put(item, i))) i++;
      if (i++ >= places) return null;
    }
    return { busyShown, quietShown };
  };

  const rmax = Math.min(200, width / 2 - r0 - 6);
  let found: Try | null = null, outerRadius = 0;
  for (let n = Math.min(E + Q, MAX_PLACES); n > 0 && !found; n--)
    for (let places = n; places <= Math.min(MAX_RING, n + 4) && !found; places++)
      for (let k = 0, r = Math.min(150, rmax); r <= rmax && !found; k++, r = Math.min(150, rmax) + k * RADIUS_STEP)
        for (let t = 0; t < TURNS && !found; t++)
          for (let d = 0; d < 2 && !found; d++) {
            const turnKey = (places * TURNS + t) * 2 + d;
            found = seat(n, places, r, t * 360 / places / TURNS, d ? -1 : 1, turnKey * 64 + k, turnKey);
            outerRadius = r;
          }
  const seats: { item: number; x: number; y: number; box: MapBox }[] = [];
  if (found) for (let i = 0; i < ring; i++) if (at[i] >= 0) {
    const item = at[i], x = px[i], y = py[i];
    seats.push({ item, x, y, box: [x - half[item], y - r0, x + half[item], y + below[item]] });
  }
  const t2 = Math.min(top, ...seats.map(p => p.box[1])), b2 = Math.max(bottom, ...seats.map(p => p.box[3]));
  const cx = width / 2, cy = 18 - t2, height = 36 - t2 + b2;
  const shift = (b: MapBox): MapBox => [b[0] + cx, b[1] + cy, b[2] + cx, b[3] + cy];
  const inner = rel.map(p => ({ x: cx + p.x, y: cy + p.y }));
  const outer = seats.map((p): OuterNode => {
    const x = cx + p.x, y = cy + p.y, box = shift(p.box);
    if (p.item === BUSY_CHIP) return { kind: 'more', tone: 'busy', ids: extra.slice(found!.busyShown).map(l => l.id), x, y, box };
    if (p.item === QUIET_CHIP) return { kind: 'more', tone: 'quiet', ids: quiet.slice(found!.quietShown).map(l => l.id), x, y, box };
    return p.item < E ? { kind: 'lane', id: extra[p.item].id, busy: true, x, y, box } : { kind: 'lane', id: quiet[p.item - E].id, busy: false, x, y, box };
  });
  return { cx, cy, radius, size: s.size, hub: s.size, height, inner, innerBoxes: boxes.map(shift), links: links(cx, cy, inner, s.size, s.size),
    outer, outerRadius: seats.length ? outerRadius : 0 };
}

import { workLaneProjectGroups } from './laneProjects';
import { readableByActivity, readableLastActivity, type LaneClass } from './readableLanes';
import type { LaneViewInventory as WorkLanesInventory, LaneViewLane as WorkLane, LaneViewProject as WorkProject } from '../types/laneViewTypes';
type EntryLane = { lane: WorkLane; cls: LaneClass; question: boolean; stamp?: string | null };
export type ReadableLaneEntry<T extends EntryLane = EntryLane> = { id: string; title: string; project: WorkProject | null; lanes: T[]; cls: Exclude<LaneClass, 'parked'>; question: boolean; stamp: string | null };
const classRank = { working: 0, moving: 1, idle: 2, paused: 3 } as const;
const laneStamp = (l: EntryLane) => l.stamp === undefined ? readableLastActivity(l.lane, l.cls) ?? null : l.stamp;
export function readableLaneEntries<T extends EntryLane>(inventory: Pick<WorkLanesInventory, 'projects'>, lanes: readonly T[]): ReadableLaneEntry<T>[] {
  const unparked = lanes.filter(l => l.cls !== 'parked');
  const byId = new Map(unparked.map(l => [l.lane.lane_id, l]));
  const groups = workLaneProjectGroups({ ...inventory, lanes: unparked.map(l => l.lane) } as WorkLanesInventory);
  return groups.map(group => {
    const members = group.lanes.map(l => byId.get(l.lane_id)!).filter(Boolean);
    const busiest = [...members].sort((a, b) => classRank[a.cls as keyof typeof classRank] - classRank[b.cls as keyof typeof classRank])[0];
    const mostRecent = readableByActivity(members, laneStamp)[0];
    return { id: group.project?.project_id ?? busiest.lane.lane_id, title: group.project?.title ?? busiest.lane.title, project: group.project, lanes: members, cls: busiest.cls as Exclude<LaneClass, 'parked'>, question: members.some(l => l.question), stamp: laneStamp(mostRecent) };
  });
}
export type ReadableLaneSection<T extends EntryLane = EntryLane> = { cls: Exclude<LaneClass, 'parked'>; entries: ReadableLaneEntry<T>[] };
export function readableLaneSections<T extends EntryLane>(entries: ReadableLaneEntry<T>[], held?: ReadableLaneSection<T>[]): ReadableLaneSection<T>[] {
  const classes = ['working', 'moving', 'idle', 'paused'] as const;
  return classes.map(cls => {
    const group = entries.filter(e => e.cls === cls);
    const ranked = [...readableByActivity(group.filter(e => e.question), e => e.stamp), ...readableByActivity(group.filter(e => !e.question), e => e.stamp)];
    if (!held) return { cls, entries: ranked };
    const prior = held.find(s => s.cls === cls)?.entries ?? [];
    const ids = new Set(prior.map(e => e.id));
    const result = prior.map(e => group.find(n => n.id === e.id)).filter((e): e is ReadableLaneEntry<T> => !!e);
    for (const e of ranked.filter(e => !ids.has(e.id))) {
      const before = result.findIndex(existing => ranked.indexOf(existing) > ranked.indexOf(e));
      if (before < 0) result.push(e); else result.splice(before, 0, e);
    }
    return { cls, entries: result };
  });
}
export function readableMapEntries<T extends EntryLane>(entries: ReadableLaneEntry<T>[]) {
  const recent = (xs: ReadableLaneEntry<T>[]) => readableByActivity(xs, e => e.stamp);
  const busy = entries.filter(e => e.cls === 'working' || e.cls === 'moving');
  const quiet = recent(entries.filter(e => e.cls === 'idle' || e.cls === 'paused'));
  if (busy.length <= 6) return { inner: busy, extra: [] as ReadableLaneEntry<T>[], quiet };
  const ranked = [...recent(busy.filter(e => e.question)), ...recent(busy.filter(e => !e.question && e.cls === 'working')), ...recent(busy.filter(e => !e.question && e.cls === 'moving'))];
  return { inner: ranked.slice(0, 6), extra: ranked.slice(6), quiet };
}

/** A project's dots fan around its outward-facing side. Points are relative to the hub. */
export function projectDotAt(p: MapPoint, size: number, index: number, count: number): MapPoint {
  const angle = Math.atan2(p.y, p.x) + 2 * Math.PI * (index - (count - 1) / 2) / count;
  const radius = size / 2 + 7;
  return { x: p.x + radius * Math.cos(angle), y: p.y + radius * Math.sin(angle) };
}
/** Interpolate radius and shortest angle, keeping nodes from cutting through the hub. A place that does not move stays exactly put. */
export function mapSwing(a: MapPoint, b: MapPoint, t: number): MapPoint {
  if (a.x === b.x && a.y === b.y) return { x: a.x, y: a.y };
  const ra = Math.hypot(a.x, a.y), rb = Math.hypot(b.x, b.y), start = Math.atan2(a.y, a.x);
  const delta = ((Math.atan2(b.y, b.x) - start + 3 * Math.PI) % (2 * Math.PI)) - Math.PI;
  const radius = ra + (rb - ra) * t, angle = start + delta * t;
  return { x: radius * Math.cos(angle), y: radius * Math.sin(angle) };
}

/**
 * Join adjacent visible members at their current centres, behind their opaque marks.
 * Each gap takes the short arc, including across the ±π seam. Use the mean radius
 * while the two marks are moving between rings.
 */
export function projectConnector(ids: readonly string[], positions: ReadonlyMap<string, MapPoint>, cx: number, cy: number): string | null {
  let previous: MapPoint | undefined;
  let path = '';
  for (const id of ids) {
    const point = positions.get(id);
    if (!point) continue;
    if (previous) {
      const r = (Math.hypot(previous.x, previous.y) + Math.hypot(point.x, point.y)) / 2;
      // Break a half-circle tie in dot order, even with trigonometric rounding.
      const clockwise = previous.x * point.y - previous.y * point.x >= -1e-9;
      if (!path) path = `M ${cx + previous.x} ${cy + previous.y}`;
      path += ` A ${r} ${r} 0 0 ${clockwise ? 1 : 0} ${cx + point.x} ${cy + point.y}`;
    }
    previous = point;
  }
  return path || null;
}

type ProjectNode = MapName & { entry: ReadableLaneEntry; group?: string };
type ProjectPlace = MapPoint & { node: ProjectNode; ring: 'in' | 'out'; hideLabel?: boolean };
type ProjectPlan = {
  cx: number; cy: number; height: number; radius: number; outerRadius: number; size: number; hub: number;
  inner: MapPoint[]; outer: OuterNode[]; links: MapLink[]; innerBoxes?: MapBox[];
};
/**
 * `back` names, for each state, the outer places that step back while it is shown: a lane or project by its id, a +N as `+busy`
 * or `+quiet`. They keep their place in `at` and `outer` and are not drawn, pressed or focused in that state, so every reader of
 * `at` or `outer` that means the places shown (drawing, pressing, focus, a name's room, a no-touch check) skips them.
 */
type ProjectState = { plans: Record<string, ProjectPlan>; at: Record<string, Record<string, ProjectPlace>>; dots: Record<string, string[]>; names: Record<string, { x: number; y: number; title: string } | null>; back: Record<string, string[]> };
type RelativePlace = MapPoint & { node?: ProjectNode; chip?: { tone: 'busy' | 'quiet'; ids: string[] }; box: MapBox };
/** `active`, `extra` and `quiet` are who stands on each ring, in the order the rings take them. */
type RelativePlan = { hiddenLabels?: Set<string>; radius: number; size: number; inner: (MapPoint & { node: ProjectNode; box: MapBox })[]; outer: RelativePlace[]; outerRadius: number; top: number; bottom: number; pad: number; minHeight: number;
  active: ProjectNode[]; extra: ProjectNode[]; quiet: ProjectNode[] };
const angleClock = (p: MapPoint) => (Math.atan2(p.x, -p.y) * 180 / Math.PI + 360) % 360;
const angleDistance = (a: number, b: number) => { const d = Math.abs(a - b) % 360; return Math.min(d, 360 - d); };
const touches = (a: MapBox, b: MapBox, gap: number) => a[0] < b[2] + gap && b[0] < a[2] + gap && a[1] < b[3] + gap && b[1] < a[3] + gap;
const expandProjectBox = (box: MapBox, x: number, y: number, size: number, node?: ProjectNode): MapBox => node?.entry.project && !node.group ? [Math.min(box[0], x - size / 2 - 11), y - size / 2 - 11, Math.max(box[2], x + size / 2 + 11), box[3] + 11] : box;
/** An open project's plan starts from the closed plan; `anchor` is where the project stood on it and `members` are its lanes. */
type PlanHint = { labels?: MapLabels; minRadius: number; closed?: RelativePlan; anchor?: { id: string; ring: 'in' | 'out'; rad: number; deg: number }; members?: ProjectNode[] };
/* An open project's outer circle: each place may sway this far from where the rule below aims it, tried in these steps (degrees). */
const SWAY = 60, SWAY_STEP = 2, MEMBER_WEIGHT = 4, MAX_UNIT = 36;
/** Bounds of each rendered line relative to the centre of its button. */
type MapLabels = { project: string; heading?: number; boxes: Record<string, MapBox[]> };

function captionAt(place: RelativePlace, labels: MapLabels): MapBox[] {
  const lines = place.node && labels.boxes[place.node.id];
  return (lines || []).map(([l,t,r,b]) => [place.x+l, place.y+t, place.x+r, place.y+b]);
}

function overlap(a: MapBox[], b: MapBox[]) {
  let area = 0;
  for (const x of a) for (const y of b) {
    if (touches(x, y, 0)) area += (Math.min(x[2], y[2]) - Math.max(x[0], y[0]))
      * (Math.min(x[3], y[3]) - Math.max(x[1], y[1]));
  }
  return area;
}

/** Test the original positions first, then both directions in increasing order.
 * Only crossing text can trigger a turn. A circle touching text cannot. */
function turnInner(at: (turn: number) => RelativePlan['inner'], labels: MapLabels, outer: RelativePlace[]) {
  const rim = outer.map(p => ({ node: p.node, lines: captionAt(p, labels) }));
  const assess = (degrees: number) => {
    const inner = at(degrees * Math.PI / 180), hidden = new Set<string>();
    const text = inner.map(p => captionAt(p, labels));
    let fixed = 0, dim = 0;
    for (const [i, lines] of text.entries()) {
      for (let j = 0; j < i; j++) fixed += overlap(lines, text[j]);
      for (const q of rim) {
        const area = overlap(lines, q.lines);
        if (!area || !q.node) continue;
        if (q.node.entry.cls === 'working' || q.node.entry.cls === 'moving') fixed += area;
        else { dim += area; hidden.add(q.node.id); }
      }
    }
    return { inner, hidden, fixed, dim };
  };
  let best = assess(0);
  for (let d = 0.25; d <= 45; d += 0.25) {
    for (const turn of [d, -d]) {
      if (!best.fixed && !best.dim) return best;
      const next = assess(turn);
      if (next.fixed < best.fixed || (next.fixed === best.fixed && next.dim < best.dim)) best = next;
    }
  }
  return best;
}

function projectPlan(nodes: ProjectNode[], width: number, hint: PlanHint): RelativePlan {
  let active: ProjectNode[], extra: ProjectNode[], quiet: ProjectNode[];
  const closed = hint.closed, anchor = hint.anchor;
  if (closed && anchor) {
    // Each ring holds who it holds on the closed map, the project replaced by its lanes. An opened inner ring holds at most
    // eight: the project's own lanes first, then the others in order. The rest are left out until it closes.
    const swap = (list: ProjectNode[]) => list.flatMap(n => n.id === anchor.id ? hint.members! : [n]);
    const kept = new Set([...hint.members!, ...closed.active.filter(n => n.id !== anchor.id)].slice(0, 8));
    active = swap(closed.active).filter(n => kept.has(n)); extra = swap(closed.extra); quiet = swap(closed.quiet);
  } else {
    const isBusy = (n: ProjectNode) => n.entry.cls === 'working' || n.entry.cls === 'moving';
    const busy = nodes.filter(isBusy), recent = (group: ProjectNode[]) => readableByActivity(group, n => n.entry.stamp);
    const ranked = [...recent(busy.filter(n => n.entry.question)), ...recent(busy.filter(n => !n.entry.question && n.entry.cls === 'working')), ...recent(busy.filter(n => !n.entry.question && n.entry.cls !== 'working'))];
    active = busy.length <= 6 ? busy : ranked.slice(0, 6);
    extra = ranked.filter(n => !active.includes(n));
    quiet = readableByActivity(nodes.filter(n => !isBusy(n)), n => n.entry.stamp);
  }
  const indexes = active.flatMap((n, i) => n.group ? [i] : []);
  const rot = indexes.length && hint.anchor?.ring === 'in' ? hint.anchor.rad - (-Math.PI / 2 + 2 * Math.PI * (indexes.reduce((a, b) => a + b, 0) / indexes.length) / active.length) : 0;
  const wide = !quiet.length && !extra.length;
  const size = wide ? 52 : 46;
  // A project that opens on the outer circle leaves the inner ring as the closed map has it.
  const still = closed && anchor?.ring === 'out' ? closed : undefined;
  const radius = still ? still.radius : wide ? (active.length > 6 ? 118 : 108) : active.length <= 4 ? 94 : active.length === 5 ? 96 : active.length === 6 ? 98 : 104;
  const innerAt = (turn: number) => active.map((node, i) => {
    const angle = -Math.PI / 2 + rot + turn + 2 * Math.PI * i / active.length, x = radius * Math.cos(angle), y = radius * Math.sin(angle);
    const base = wide ? [x - Math.max(size / 2, Math.min(124, 12 + 7.1 * node.title.length) / 2), y - size / 2, x + Math.max(size / 2, Math.min(124, 12 + 7.1 * node.title.length) / 2), y + size / 2 + 5 + 16 * Math.ceil(7.1 * node.title.length / 112) + 13] as MapBox : innerBox(x, y, node.title);
    return { node, x, y, box: expandProjectBox(base, x, y, size, node) };
  });
  const adjusted = closed && anchor?.ring === 'in' && width >= OUTER_STAYS_FROM && hint.labels
    ? turnInner(innerAt, hint.labels, closed.outer) : undefined;
  const inner = still?.inner ?? adjusted?.inner ?? innerAt(0);
  if (wide) {
    const boxes: MapBox[] = [[-radius - size / 2, -radius - size / 2, radius + size / 2, radius + size / 2], ...inner.map(p => p.box)];
    return { radius, size, inner, outer: [], outerRadius: 0, top: Math.min(...boxes.map(b => b[1])), bottom: Math.max(...boxes.map(b => b[3])), pad: 24, minHeight: 404, active, extra, quiet };
  }
  const edge = width / 2 - 3, maxRadius = Math.min(200, width / 2 - 26), total = extra.length + quiet.length;
  // Measure each label once. The exhaustive candidate search below only moves these boxes;
  // flat arrays avoid allocating a box and callback closures for every attempted placement.
  const outerNodes = [...extra, ...quiet], E = extra.length, Q = quiet.length, busyChip = total, quietChip = total + 1;
  const half = new Float64Array(total + 2), above = new Float64Array(total + 2), below = new Float64Array(total + 2);
  outerNodes.forEach((node, i) => {
    const box = expandProjectBox(outerBox(0, 0, node.title), 0, 0, 40, node);
    half[i] = box[2]; above[i] = -box[1]; below[i] = box[3];
  });
  half[busyChip] = half[quietChip] = above[busyChip] = above[quietChip] = below[busyChip] = below[quietChip] = 20;
  const fixed = Float64Array.from(inner.flatMap(p => p.box));
  type Units = { sin: Float64Array; cos: Float64Array; order: number[] };
  const unitCache = new Map<string, Units>();
  const unitsFor = (places: number, turn: number, dir: number): Units => {
    const key = `${places}:${turn}:${dir}`, cached = unitCache.get(key); if (cached) return cached;
    const angles = Array.from({length:places}, (_,i) => (720 + dir * (turn + i * 360 / places)) % 360);
    const lean = (a: number) => Math.min(a, Math.abs(180 - a), 360 - a);
    const units = {sin:Float64Array.from(angles, a=>Math.sin(a*Math.PI/180)),cos:Float64Array.from(angles, a=>Math.cos(a*Math.PI/180)),order:angles.map((_,i)=>i).sort((a,b)=>lean(angles[a])-lean(angles[b]) || a-b)};
    unitCache.set(key,units); return units;
  };
  const seat = (n: number, places: number, ro: number, turn: number, dir: number): RelativePlace[] | null => {
    const all = total <= n, hasQuietChip = !all && Q > 0, extraShown = all || E <= n - 1 ? E : n - 1 - (hasQuietChip ? 1 : 0);
    if (extraShown < 0) return null;
    const hasExtraChip = extraShown < E, quietShown = all ? Q : hasExtraChip ? 0 : n - 1 - E;
    const units = unitsFor(places,turn,dir), at = new Int32Array(places).fill(-1), px = new Float64Array(places), py = new Float64Array(places);
    const left = new Float64Array(places), right = new Float64Array(places), top = new Float64Array(places), bottom = new Float64Array(places);
    for (let i=0;i<places;i++) {px[i]=ro*units.sin[i];py[i]=-ro*units.cos[i];}
    const put = (item: number, i: number) => {
      const x=px[i], y=py[i], l=x-half[item], r=x+half[item], t=y-above[item], b=y+below[item];
      if (l < -edge || r > edge) return false;
      for (let f=0;f<fixed.length;f+=4) if (l<fixed[f+2]+5 && fixed[f]<r+5 && t<fixed[f+3]+5 && fixed[f+1]<b+5) return false;
      for (let j=0;j<places;j++) if (at[j]>=0 && l<right[j]+3 && left[j]<r+3 && t<bottom[j]+3 && top[j]<b+3) return false;
      at[i]=item; left[i]=l;right[i]=r;top[i]=t;bottom[i]=b; return true;
    };
    for (let e=0;e<extraShown;e++) { let placed=false; for(const i of units.order) if(at[i]<0 && put(e,i)) {placed=true;break;} if(!placed) return null; }
    let i=0;
    const placeNext = (item: number) => {while(i<places && (at[i]>=0 || !put(item,i))) i++; return i++<places;};
    for (let q=0;q<quietShown;q++) if(!placeNext(E+q)) return null;
    if (hasExtraChip && !placeNext(busyChip)) return null;
    if (hasQuietChip && !placeNext(quietChip)) return null;
    const result: RelativePlace[]=[];
    for (let j=0;j<places;j++) if(at[j]>=0) {
      const item=at[j], x=px[j], y=py[j], node=outerNodes[item];
      const chip = item===busyChip ? {tone:'busy' as const,ids:extra.slice(extraShown).map(v=>v.id)} : item===quietChip ? {tone:'quiet' as const,ids:quiet.slice(quietShown).map(v=>v.id)} : undefined;
      result.push({...(node?{node}:{}),...(chip?{chip}:{}),x,y,box:expandProjectBox(outerBox(x,y,node?.title),x,y,40,node)});
    }
    return result;
  };
  const placeAt = (item: number, x: number, y: number): RelativePlace => {
    const node = outerNodes[item] as ProjectNode | undefined;
    return { ...(node ? { node } : {}), x, y, box: expandProjectBox(outerBox(x, y, node?.title), x, y, 40, node) };
  };
  /**
   * The outer circle of a project that opens on it. Nothing is searched afresh: every place starts from where it stood on
   * the closed map. The project's lanes stand next to each other in order, centred where the project stood, each name 8
   * clear of the one before it and as close as steps of 2 degrees allow, never wider apart than a unit, with a unit and a
   * half clear on each side; the other places keep their order and close up evenly over the rest of the circle (a unit is
   * the circle shared by all places and one spare, at most 36 degrees, so a sparse circle does not move). Each place then
   * sways the least it must (squared degrees, a project's lanes weighing four times) to clear the edge, the inner names and
   * its neighbours, the project's lanes still 8 apart.
   * Of the circles from the closed map's radius outward, the one with the least sway is taken, so a map with room for it
   * keeps still. If the places cannot all stand on any, the least recent quiet lanes fold into +N, then busy lanes, as on
   * the closed map; the open project's own lanes fold last.
   */
  const reseat = (closed: RelativePlan): { places: RelativePlace[]; r: number } | null => {
    const start = Math.min(Math.max(150, hint.minRadius, closed.outerRadius), maxRadius), anchor = hint.anchor!.deg;
    const was = new Map<string, number>();
    for (const p of [...closed.inner, ...closed.outer]) if (p.node) was.set(p.node.id, angleClock(p));
    const chipWas: Record<'busy' | 'quiet', number | undefined> = { busy: undefined, quiet: undefined };
    for (const p of closed.outer) if (p.chip) chipWas[p.chip.tone] = angleClock(p);
    const tone = (i: number) => i < E ? 'busy' as const : 'quiet' as const;
    const hidden = new Set<number>();
    outerNodes.forEach((node, i) => { if (!node.group && !was.has(node.id)) hidden.add(i); });
    const down = (from: number, to: number, group: boolean) => Array.from({ length: from - to }, (_, k) => from - 1 - k).filter(i => !!outerNodes[i].group === group);
    const foldable = [...down(total, E, false), ...down(E, 0, false), ...down(total, 0, true)].filter(i => !hidden.has(i));
    const span = Math.hypot(2 * Math.max(...half) + 8, Math.max(...above) + Math.max(...below) + 8);
    const W = 2 * SWAY / SWAY_STEP + 1, mid = SWAY / SWAY_STEP;
    type Aim = { item: number; target: number; weight: number };
    const settle = (round: Aim[], ro: number): { places: (RelativePlace & { item: number })[]; sway: number } | null => {
      const n = round.length, reach = 2 * Math.asin(Math.min(1, span / (2 * ro))) * 180 / Math.PI;
      if (!n) return { places: [], sway: 0 };
      // The places are walked once round the circle in order, starting after the widest gap between their aims,
      // where the first and the last are least likely to meet.
      let cut = 0;
      for (let i = 1, widest = round[0].target + 360 - round[n - 1].target; i < n; i++) if (round[i].target - round[i - 1].target > widest) { widest = round[i].target - round[i - 1].target; cut = i; }
      const aims = [...round.slice(cut), ...round.slice(0, cut).map(aim => ({ ...aim, target: aim.target + 360 }))];
      const px = new Float64Array(n * W), py = new Float64Array(n * W), ok = new Uint8Array(n * W);
      const angle = (i: number, k: number) => aims[i].target + (k - mid) * SWAY_STEP;
      for (let i = 0; i < n; i++) for (let k = 0; k < W; k++) {
        const t = angle(i, k) * Math.PI / 180, x = ro * Math.sin(t), y = -ro * Math.cos(t), item = aims[i].item, at = i * W + k;
        const l = x - half[item], r = x + half[item], top = y - above[item], b = y + below[item];
        px[at] = x; py[at] = y; ok[at] = l < -edge || r > edge ? 0 : 1;
        for (let f = 0; f < fixed.length && ok[at]; f += 4) if (l < fixed[f + 2] + 5 && fixed[f] < r + 5 && top < fixed[f + 3] + 5 && fixed[f + 1] < b + 5) ok[at] = 0;
      }
      // Two lanes of the opened project keep 8 between them, as their aims do; any other two places keep 3.
      const clear = (a: number, b: number) => {
        const p = aims[(a / W) | 0].item, q = aims[(b / W) | 0].item, g = outerNodes[p]?.group && outerNodes[q]?.group ? 8 : 3;
        return !(px[a] - half[p] < px[b] + half[q] + g && px[b] - half[q] < px[a] + half[p] + g && py[a] - above[p] < py[b] + below[q] + g && py[b] - above[q] < py[a] + below[p] + g);
      };
      const moved = (i: number, k: number) => aims[i].weight * ((k - mid) * SWAY_STEP) ** 2;
      // cost[i * W + k] is the least sway of places 0 to i with place i at its angle k, each clear of the one before it.
      const cost = new Float64Array(n * W), from = new Int16Array(n * W), low = new Float64Array(W), lowAt = new Int16Array(W);
      for (let k = 0; k < W; k++) cost[k] = ok[k] ? moved(0, k) : Infinity;
      for (let i = 1; i < n; i++) {
        const before = (i - 1) * W;
        for (let k = 0, run = Infinity, runAt = -1; k < W; k++) { if (cost[before + k] < run) { run = cost[before + k]; runAt = k; } low[k] = run; lowAt[k] = runAt; }
        for (let k = 0; k < W; k++) {
          const here = i * W + k, a = angle(i, k);
          let c = Infinity, at = -1;
          if (ok[here]) {
            // Places further back than `reach` cannot touch this one, so only the best of them is looked at.
            const far = Math.min(W - 1, Math.floor((a - reach - aims[i - 1].target) / SWAY_STEP) + mid);
            if (far >= 0 && low[far] < c) { c = low[far]; at = lowAt[far]; }
            for (let kk = Math.max(0, far + 1); kk < W && angle(i - 1, kk) < a; kk++) if (cost[before + kk] < c && clear(here, before + kk)) { c = cost[before + kk]; at = kk; }
            c += moved(i, k);
          }
          cost[here] = c; from[here] = at;
        }
      }
      // The least sway whose last place also stays clear of the first, and whose places further apart are clear too.
      const last = (n - 1) * W, ends = Array.from({ length: W }, (_, k) => k).filter(k => cost[last + k] < Infinity).sort((a, b) => cost[last + a] - cost[last + b] || a - b);
      for (const end of ends) {
        const ks = [end];
        for (let i = n - 1; i > 0; i--) ks.unshift(from[i * W + ks[0]]);
        if (n > 1 && !(angle(n - 1, end) < angle(0, ks[0]) + 360 && clear(last + end, ks[0]))) continue;
        if (ks.some((ka, i) => ks.some((kb, j) => j > i + 1 && !(i === 0 && j === n - 1) && !clear(i * W + ka, j * W + kb)))) continue;
        return { places: ks.map((k, i) => ({ ...placeAt(aims[i].item, px[i * W + k], py[i * W + k]), item: aims[i].item })), sway: cost[last + end] };
      }
      return null;
    };
    for (;;) {
      const shown = outerNodes.map((_, i) => i).filter(i => !hidden.has(i)), members = shown.filter(i => outerNodes[i].group);
      const others = shown.filter(i => !outerNodes[i].group).map(i => ({ item: i, was: was.get(outerNodes[i].id)! }));
      const chips = ([['busy', busyChip], ['quiet', quietChip]] as const).filter(([t]) => [...hidden].some(i => tone(i) === t));
      for (const [t, item] of chips) others.push({ item, was: chipWas[t] ?? anchor });
      let aimsAt: (ro: number) => Aim[];
      if (members.length) {
        const m = members.length, unit = Math.min(360 / (others.length + m + 1), MAX_UNIT);
        const boxOn = (item: number, deg: number, ro: number): MapBox => { const t = deg * Math.PI / 180, x = ro * Math.sin(t), y = -ro * Math.cos(t); return [x - half[item], y - above[item], x + half[item], y + below[item]]; };
        const rest = others.map(o => ({ item: o.item, off: (o.was - anchor + 720) % 360 })).sort((a, b) => a.off - b.off);
        aimsAt = ro => {
          // The gaps between the lanes, measured where they will stand: centred on the anchor on the circle of radius ro. Each gap
          // is the least whole number of steps, or a unit, that keeps its two lanes 8 apart; a gap changing recentres the
          // rest, so the gaps are settled again until none changes, then grown where a pair still comes closer than 8.
          const gaps = members.map((_, j): number => j ? SWAY_STEP : 0);
          const offsets = () => gaps.reduce<number[]>((offs, gap, j) => [...offs, j ? offs[j - 1] + gap : 0], []);
          const close = (j: number) => { const offs = offsets(), from = anchor - offs[m - 1] / 2; return touches(boxOn(members[j - 1], from + offs[j - 1], ro), boxOn(members[j], from + offs[j], ro), 8); };
          for (let round = 0, changed = true; changed && round < 2 * m; round++) {
            changed = false;
            for (let j = 1; j < m; j++) {
              const was = gaps[j];
              for (gaps[j] = SWAY_STEP; gaps[j] < unit && close(j); gaps[j] = Math.min(gaps[j] + SWAY_STEP, unit));
              if (gaps[j] !== was) changed = true;
            }
          }
          for (let j = 1; j < m;) if (gaps[j] < unit && close(j)) { gaps[j] = Math.min(gaps[j] + SWAY_STEP, unit); j = 1; } else j++;
          const offs = offsets(), spread = offs[m - 1], side = spread / 2 + 1.5 * unit;
          const beside = (off: number) => Math.min(Math.max(off, side), 360 - side);
          const lo = rest.length ? rest[0].off : 0, hi = rest.length ? rest[rest.length - 1].off : 0, a = beside(lo), b = beside(hi);
          return [...members.map((item, j) => ({ item, target: anchor - spread / 2 + offs[j], weight: MEMBER_WEIGHT })),
            ...rest.map(o => ({ item: o.item, target: anchor + (hi > lo ? a + (o.off - lo) * (b - a) / (hi - lo) : a), weight: 1 }))];
        };
      } else { const aims = others.sort((a, b) => a.was - b.was).map(o => ({ item: o.item, target: o.was, weight: 1 })); aimsAt = () => aims; }
      // The circle that lets the places sway least is taken, the narrower of equals; every state then takes the widest.
      let settled: ReturnType<typeof settle> = null, ro = start;
      for (let r = start; r <= maxRadius && settled?.sway !== 0; r += 4) {
        const tried = settle(aimsAt(r), r);
        if (tried && (!settled || tried.sway < settled.sway)) { settled = tried; ro = r; }
      }
      if (settled) return {
        places: settled.places.map(({ item, ...place }) => {
          const ids = (t: 'busy' | 'quiet') => outerNodes.flatMap((node, j) => hidden.has(j) && tone(j) === t ? [node.id] : []);
          return item === busyChip ? { ...place, chip: { tone: 'busy' as const, ids: ids('busy') } } : item === quietChip ? { ...place, chip: { tone: 'quiet' as const, ids: ids('quiet') } } : place;
        }), r: ro,
      };
      // Fold the next lane. A +N never counts one lane while another of its kind can join it.
      const fold = () => {
        const next = foldable.shift();
        if (next === undefined) return false;
        if (chipWas[tone(next)] === undefined) chipWas[tone(next)] = was.get(outerNodes[next].id) ?? anchor;
        hidden.add(next);
        return true;
      };
      const first = foldable[0];
      if (!fold()) return null;
      if ([...hidden].filter(i => tone(i) === tone(first)).length === 1 && foldable.length && tone(foldable[0]) === tone(first) && !outerNodes[foldable[0]].group === !outerNodes[first].group) fold();
    }
  };
  const search = (): { places: RelativePlace[]; r: number } | null => {
    for (let n = Math.min(total, 18); n > 0; n--) for (let k = n; k <= Math.min(20, n + 4); k++)
      for (let r = Math.min(Math.max(150, hint.minRadius), maxRadius); r <= maxRadius; r += 4)
        for (let turn = 0; turn < 360 / k; turn += 180 / k) for (const dir of [1, -1]) {
          const places = seat(n, k, r, turn, dir);
          if (places) return { places, r };
        }
    return null;
  };
  // A project that opens on the inner ring leaves the outer circle as the closed map has it.
  const best = closed && anchor ? anchor.ring === 'in' ? { places: closed.outer, r: closed.outerRadius } : reseat(closed) ?? search() : search();
  const outer = best?.places ?? [];
  return { hiddenLabels: adjusted?.hidden, radius, size, inner, outer, outerRadius: best?.r ?? 0, top: Math.min(-size / 2, ...inner.map(p => p.box[1]), ...outer.map(p => p.box[1])), bottom: Math.max(size / 2, ...inner.map(p => p.box[3]), ...outer.map(p => p.box[3])), pad: 18, minHeight: 0, active, extra, quiet };
}
/* An opened project's name: about 7 either side of its line and 14 plus 6.9 a letter wide. Round an outer project's line it may
   stand on the circle, then just outside or inside it, at these offsets (the mock's of 2026-12-19). */
const nameBox = (x: number, y: number, title: string): MapBox => { const w = 14 + 6.9 * title.length; return [x - w / 2, y - 7, x + w / 2, y + 7]; };
const NAME_OFFSETS = [0, 18, -18, 28, -28, 38, -38, 48];
/* At full width every outer button keeps its position and remains available.
   Narrower maps still step the entire place back when it would get in the way. */
const OUTER_STAYS_FROM = 440;
/** Compute the closed layout and the layout for every project visible on it. */
export function lanesMapStates(entries: ReadableLaneEntry[], width: number, labels?: MapLabels): ProjectState {
  const ranked = readableMapEntries(entries);
  if (!entries.some(e => e.project)) {
    const single = !ranked.extra.length && !ranked.quiet.length;
    const raw = single ? mapLayout(ranked.inner.length, width) : ringedMapLayout(ranked.inner, ranked.extra, ranked.quiet, width);
    const plan = raw as ProjectPlan;
    const at: Record<string, ProjectPlace> = {};
    // Places are relative to the hub, as in every state below.
    ranked.inner.forEach((entry, i) => { at[entry.id] = { x: raw.inner[i].x - raw.cx, y: raw.inner[i].y - raw.cy, node: {id: entry.id, title: entry.title, entry}, ring: 'in' }; });
    if (!single) (raw as ReturnType<typeof ringedMapLayout>).outer.forEach(place => { if (place.kind === 'lane') { const entry = entries.find(e => e.id === place.id)!; at[entry.id] = { x: place.x - raw.cx, y: place.y - raw.cy, node: {id: entry.id, title: entry.title, entry}, ring: 'out' }; } });
    return { plans: { '': plan }, at: { '': at }, dots: {}, names: {}, back: { '': [] } };
  }
  const top: ProjectNode[] = entries.map(entry => ({id: entry.id, title: entry.title, entry}));
  const where = (plan: RelativePlan) => {
    const at: Record<string, ProjectPlace> = {};
    plan.inner.forEach(p => { at[p.node.id] = {x:p.x, y:p.y, node:p.node, ring:'in'}; });
    plan.outer.forEach(p => { if (p.node) at[p.node.id] = {x:p.x, y:p.y, node:p.node, ring:'out', ...(plan.hiddenLabels?.has(p.node.id) && {hideLabel:true})}; });
    return at;
  };
  const build = (minRadius: number) => {
    const closed = projectPlan(top, width, {minRadius}), plans: Record<string, RelativePlan> = {'': closed}, at: Record<string, Record<string, ProjectPlace>> = {'': where(closed)};
    for (const entry of entries.filter(e => e.project && at[''][e.id])) {
      const was = at[''][entry.id];
      const members: ProjectNode[] = entry.lanes.map(member => ({id: member.lane.lane_id, title: member.lane.title, group: entry.id, entry: {id: member.lane.lane_id, title: member.lane.title, project:null, lanes:[member], cls:member.cls as Exclude<LaneClass, 'parked'>, question:member.question, stamp:entry.stamp}}));
      plans[entry.id] = projectPlan(top, width, { minRadius, closed, members, labels: labels?.project === entry.id ? labels : undefined, anchor: {id:entry.id, ring:was.ring, rad:Math.atan2(was.y,was.x), deg:angleClock(was)} });
      at[entry.id] = where(plans[entry.id]);
    }
    return {plans, at};
  };
  // Every state shares the widest outer circle any of them needs.
  let result = build(0), widest = 0;
  for (;;) {
    widest = Math.max(...Object.values(result.plans).map(p => p.outerRadius));
    if (!Object.values(result.plans).some(p => p.outerRadius && p.outerRadius < widest)) break;
    result = build(widest);
  }
  // While a project on the inner ring is open on a map narrower than OUTER_STAYS_FROM, an outer place whose box comes closer
  // than 3 to an inner box steps back.
  const back: ProjectState['back'] = {};
  for (const [key, plan] of Object.entries(result.plans)) back[key] = key && width < OUTER_STAYS_FROM && result.at[''][key].ring === 'in'
    ? plan.outer.filter(p => plan.inner.some(q => touches(p.box, q.box, 3))).map(p => p.node ? p.node.id : `+${p.chip!.tone}`) : [];
  const dots: ProjectState['dots'] = {}, names: ProjectState['names'] = {};
  for (const entry of entries.filter(e => e.project)) {
    const was = result.at[''][entry.id], opened = result.at[entry.id];
    dots[entry.id] = !was || !opened ? entry.lanes.map(l => l.lane.lane_id) : entry.lanes.map(l => {
      const point = opened[l.lane.lane_id], delta = point ? ((angleClock(point) - angleClock(was) + 540) % 360) - 180 : 0;
      return {id:l.lane.lane_id, delta};
    }).sort((a,b) => a.delta - b.delta).map(v => v.id);
    if (!opened) continue;
    // Only shown places count: a stepped-back place is not drawn in this state.
    const plan = result.plans[entry.id], hidden = new Set(back[entry.id]), shownOuter = plan.outer.filter(p => !hidden.has(p.node ? p.node.id : `+${p.chip!.tone}`));
    const taken = [...plan.inner.map(p => p.box), ...shownOuter.map(p => p.box)], ps = dots[entry.id].map(id => opened[id]).filter(Boolean);
    const offsets = was.ring === 'out' ? NAME_OFFSETS : [0], spots: (MapPoint & { off: number })[] = [];
    const spotsAt = (r: number, angle: number, off: number) => offsets.forEach((dr, k) => spots.push({x:(r+dr)*Math.cos(angle), y:(r+dr)*Math.sin(angle), off:off+k/10}));
    ps.slice(1).forEach((b, i) => {
      const a = ps[i], r = (Math.hypot(a.x,a.y) + Math.hypot(b.x,b.y)) / 2, start = Math.atan2(a.y,a.x), delta = ((Math.atan2(b.y,b.x)-start+3*Math.PI)%(2*Math.PI))-Math.PI;
      // Opposite lanes have two equal gaps. Match the connector's clockwise tie break.
      spotsAt(r, start + (delta <= -Math.PI + 1e-12 ? Math.PI : delta) / 2, Math.abs(i+1-ps.length/2));
    });
    // A single shown lane on the outer circle has its project's name beside it, so that it reads as that lane's: the nearest
    // place round the circle first, never at or past the next shown place (a +N included) on either side, at most SWAY away.
    if (ps.length === 1 && was.ring === 'out') {
      const lone = angleClock(ps[0]), offs = shownOuter.map(p => (angleClock(p) - lone + 360) % 360).filter(d => d > 1e-9);
      const reach = { 1: Math.min(SWAY + SWAY_STEP, ...offs), [-1]: Math.min(SWAY + SWAY_STEP, ...offs.map(d => 360 - d)) };
      for (let k = 1; k <= SWAY / SWAY_STEP; k++) for (const side of [1, -1] as const)
        if (k * SWAY_STEP < reach[side] - 1e-9) spotsAt(Math.hypot(ps[0].x, ps[0].y), Math.atan2(ps[0].y, ps[0].x) + side * k * SWAY_STEP * Math.PI / 180, k);
    }
    const fits = ({ x, y }: MapPoint) => {
      const box = nameBox(x, y, entry.title);
      return box[0] > 4 - width/2 && box[2] < width/2 - 4 && !taken.some(b => touches(box, b, 1));
    };
    let free: MapPoint | undefined = spots.filter(fits).sort((a,b) => a.off-b.off || a.y-b.y)[0];
    if (was.ring === 'in' && width >= OUTER_STAYS_FROM && labels?.project === entry.id) {
      // Keep the heading on the connector where possible. A crowded ring
      // can leave room for it only just beside the connector.
      const visible = [...plan.inner, ...shownOuter.filter(p => !p.node || !opened[p.node.id].hideLabel)];
      const captions = visible.flatMap(p => captionAt(p, labels));
      const half = Math.max(7, (labels.heading ?? 0)/2);
      const clear = ({x,y}: MapPoint) => !overlap([[x-40,y-half,x+40,y+half]], captions);
      const misses = (q: MapPoint, size: number, p: MapPoint) =>
        Math.hypot(Math.max(0, Math.abs(p.x-q.x)-40), Math.max(0, Math.abs(p.y-q.y)-half)) >= size/2;
      if (!free || !clear(free)) {
        const gap = spots.sort((a,b) => a.off-b.off)[0] ?? ps[0] ?? was;
        const start = Math.atan2(gap.y, gap.x);
        let spare: MapPoint | undefined;
        free = undefined;
        find: for (const offset of [0, -8, 8, -16, 16, -24, 24, -32]) {
          const radius = plan.radius + offset;
          for (let d = 0; d <= 180; d++) for (const side of [1,-1]) {
            const angle = start + side*d*Math.PI/180;
            const point = {x:radius*Math.cos(angle), y:radius*Math.sin(angle)};
            if (point.y - half < plan.top || point.y + half > plan.bottom || !clear(point)) continue;
            spare ??= point;
            if (plan.inner.every(p => misses(p, plan.size, point)) && plan.outer.every(p => misses(p, OUTER.size, point))) {
              free = point;
              break find;
            }
          }
        }
        free ??= spare ?? gap;
      }
    }
    names[entry.id] = free ? {x:free.x,y:free.y,title:entry.title} : null;
  }
  // The hub stands where every state's places and its project's name fit, and the map is as tall as the tallest state.
  const reach = Object.entries(result.plans).map(([key, plan]) => {
    const name = names[key], box = name ? nameBox(name.x, name.y, name.title) : null;
    return { plan, top: Math.min(plan.top, box ? box[1] : Infinity), bottom: Math.max(plan.bottom, box ? box[3] : -Infinity) };
  });
  const cy = Math.max(...reach.map(p => p.plan.pad - p.top)), height = Math.max(...reach.map(p => Math.max(p.plan.minHeight, cy + p.bottom + p.plan.pad))), cx = width / 2;
  const plans: Record<string, ProjectPlan> = {};
  for (const [key, plan] of Object.entries(result.plans)) {
    const inner = plan.inner.map(p => ({x:cx+p.x,y:cy+p.y}));
    const shift = (b: MapBox): MapBox => [b[0]+cx,b[1]+cy,b[2]+cx,b[3]+cy];
    const outer: OuterNode[] = plan.outer.map(p => p.node ? {kind:'lane',id:p.node.id,busy:p.node.entry.cls === 'working' || p.node.entry.cls === 'moving',x:cx+p.x,y:cy+p.y,box:shift(p.box)} : {kind:'more',tone:p.chip!.tone,ids:p.chip!.ids,x:cx+p.x,y:cy+p.y,box:shift(p.box)});
    plans[key] = {cx,cy,height,radius:plan.radius,outerRadius:widest,size:plan.size,hub:plan.size,inner,outer,innerBoxes:plan.inner.map(p => shift(p.box)),links:links(cx,cy,inner,plan.size,plan.size)};
  }
  return {plans, at:result.at, dots, names, back};
}
