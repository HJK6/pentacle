import type { PentacleQuestionCard } from '../types/pentacle';
import { utcLocalizer } from './utcProse.ts';

// Question cards are written in UTC by agents and read in the device's zone. This file only
// finds the texts a card draws and hands each one to the converter chat prose uses
// (`localizeUtcInText`, through `utcLocalizer` so one card builds its formatters once), with the
// card's created time as context: it has no regex, formatter or zone logic
// of its own. Only what is drawn changes: option values, urls, ids and the stored envelope stay
// as delivered. `timeZone` exists for tests; the device zone applies without it.

// Keys of a card block that are not text the reader sees.
const NOT_TEXT = new Set(['type', 'style', 'url', 'alt', 'blob']);

type Localize = ReturnType<typeof utcLocalizer>;

function localizeValue(value: unknown, localize: Localize): unknown {
  if (typeof value === 'string') return localize(value);
  if (Array.isArray(value)) return value.map((item) => localizeValue(item, localize));
  if (!value || typeof value !== 'object') return value;
  return Object.fromEntries(Object.entries(value).map(([key, item]) => [key, NOT_TEXT.has(key) ? item : localizeValue(item, localize)]));
}

// A copy of `object` with the text under `keys` converted.
function localizeKeys<T extends object>(object: T, keys: readonly string[], localize: Localize): T {
  const next = { ...object } as Record<string, unknown>;
  for (const key of keys) if (key in next) next[key] = localizeValue(next[key], localize);
  return next as T;
}

// Option labels and descriptions as drawn. The `value` an answer sends is never touched.
export function localizeQuestionOptions<T>(options: readonly T[], createdAt: string | undefined, timeZone?: string): T[] {
  const localize = utcLocalizer(createdAt, timeZone);
  return options.map((option) => (option && typeof option === 'object' ? localizeKeys(option, ['label', 'description'], localize) : option));
}

// A parsed card with its deadline and the text of its blocks converted. Call it on the card
// `parseQuestionCard` returned: the reader's length limits apply to the words as delivered.
export function localizeQuestionCard(card: PentacleQuestionCard | null, createdAt: string | undefined, timeZone?: string): PentacleQuestionCard | null {
  return card && localizeKeys(card, ['deadline', 'blocks', 'blocks_after'], utcLocalizer(createdAt, timeZone));
}
