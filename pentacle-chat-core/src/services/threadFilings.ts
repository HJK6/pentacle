/** The filing cards of a thread's status read: what was saved for the points filed in one status call. */
export interface ThreadFilingItem {
  kind: 'spec' | 'goal' | 'lane';
  id: string;
  name: string;
  created: boolean;
  epic_id?: string;
  goal_id?: string;
  lane_id?: string;
}
export interface ThreadFilingCard { saved_at: string; order: number; items: ThreadFilingItem[] }

const object = (v: unknown): v is Record<string, unknown> => !!v && typeof v === 'object' && !Array.isArray(v);
const present = (v: unknown): v is string => typeof v === 'string' && v.length > 0;
const optional = (v: unknown) => v === undefined || present(v);

function item(v: unknown): v is ThreadFilingItem {
  return object(v) && (v.kind === 'spec' || v.kind === 'goal' || v.kind === 'lane') && present(v.id) && present(v.name)
    && typeof v.created === 'boolean' && optional(v.epic_id) && optional(v.goal_id) && optional(v.lane_id);
}

/** A card or item this client cannot read is left out; it never costs the status page. */
export function decodeThreadFilings(value: unknown): ThreadFilingCard[] {
  if (!Array.isArray(value)) return [];
  return value.flatMap(card => {
    if (!object(card) || !present(card.saved_at) || !Number.isFinite(Date.parse(card.saved_at))
      || !Number.isSafeInteger(card.order) || !Array.isArray(card.items)) return [];
    const items = card.items.filter(item);
    return items.length ? [{ saved_at: card.saved_at, order: card.order as number, items }] : [];
  });
}

/** Where a tap on a filing line goes. A spec or goal opens through its lane, so without one there is nowhere to go. */
export function threadFilingTarget(item: ThreadFilingItem): { laneId: string; goalId?: string; specId?: string } | null {
  if (item.kind === 'lane') return { laneId: item.id };
  if (!item.lane_id) return null;
  if (item.kind === 'spec') return { laneId: item.lane_id, ...(item.goal_id && { goalId: item.goal_id }), specId: item.id };
  return item.goal_id ? { laneId: item.lane_id, goalId: item.goal_id } : null;
}

/**
 * Which loaded message each card follows, by saved time. `times` are the loaded
 * messages in the order shown, null where a row has no time. The key -1 is the
 * top: a card older than every loaded message, once there is no older history.
 * Until then such a card is left out.
 */
export function placeThreadFilings(cards: readonly ThreadFilingCard[], times: readonly (string | null | undefined)[],
  exhausted: boolean): Map<number, ThreadFilingCard[]> {
  const loaded = times.map(time => Date.parse(time ?? ''));
  const placed = new Map<number, ThreadFilingCard[]>();
  if (!loaded.some(Number.isFinite)) return placed;
  for (const card of [...cards].sort((a, b) => Date.parse(a.saved_at) - Date.parse(b.saved_at) || a.order - b.order)) {
    const saved = Date.parse(card.saved_at);
    let after = -1;
    for (let index = loaded.length - 1; index >= 0 && after < 0; index--) if (loaded[index]! <= saved) after = index;
    if (after < 0 && !exhausted) continue;
    placed.set(after, [...(placed.get(after) ?? []), card]);
  }
  return placed;
}
