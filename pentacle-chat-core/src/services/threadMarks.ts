// Paths from the approved Threads phone list, on its 16-unit grid.
const marks = [
  'M2 10c2.5-6 4.5-6 6 0s3.5 6 6 0',
  'M2 11l3.5-6 3 5 3-5 2.5 4',
  'M3 8a2.5 2.5 0 1 1 5 0a2.5 2.5 0 1 0 5 0',
  'M8 2v4M8 10v4M2 8h4M10 8h4',
  'M2 12c2-8 10-8 12 0',
  'M3 4h6.5a2.2 2.2 0 0 1 0 4.4h-3a2.2 2.2 0 0 0 0 4.4H13',
  'M2 12h3.5V8.5H9V5h5',
];

/** Resolve collisions within the current thread set. Names, lanes and activity order
 * never affect the result. Membership changes may reassign a colliding shape. */
export function threadMarks(ids: readonly string[]) {
  const result = new Map<string, string>();
  const used = new Set<string>();
  for (const id of [...new Set(ids)].sort()) {
    let seed = 0;
    for (const char of id) seed = (Math.imul(seed, 31) + char.charCodeAt(0)) >>> 0;
    let path = marks[seed % marks.length];
    for (let step = 1; used.has(path) && step < marks.length; step++) {
      path = marks[(seed + step) % marks.length];
    }
    // Vary the wave's start, bend and end for lists longer than the original set.
    for (let offset = 0; used.has(path); offset++) {
      const bend = seed + offset;
      const left = 4 + bend % 9;
      const right = 4 + Math.floor(bend / 9) % 9;
      const high = Math.floor(bend / 81) % 2 === 0;
      const mid = 6 + Math.floor(bend / 162) % 5;
      const x = 8 + offset / (offset + 1);
      path = `M2 ${left}Q5 ${high ? 0 : 16} ${x} ${mid}T14 ${right}`;
    }
    used.add(path);
    result.set(id, path);
  }
  return result;
}
