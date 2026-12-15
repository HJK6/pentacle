import type { PentacleQuestionCard } from '../types/pentacle';
import { localizeUtcInText } from './utcProse';

// Question cards are written in UTC by agents and read in the device's zone. This file only
// finds the texts a card draws and hands each one to `localizeUtcInText`, the converter chat
// prose uses, with the card's created time as context: it has no regex, formatter or zone logic
// of its own. Only what is drawn changes: option values, urls, ids and the stored envelope stay
// as delivered. `timeZone` exists for tests; the device zone applies without it.

// Keys of a card block that are not text the reader sees.
const NOT_TEXT = new Set(['type', 'style', 'url', 'alt', 'blob']);

// The same value when no text in it changed, so unchanged cards keep their identity.
function localizeValue<T>(value: T, createdAt: string | undefined, timeZone: string | undefined): T {
  if (typeof value === 'string') return localizeUtcInText(value, createdAt, timeZone) as T;
  if (Array.isArray(value)) {
    const next = value.map((item) => localizeValue(item, createdAt, timeZone));
    return next.some((item, at) => item !== value[at]) ? next as T : value;
  }
  if (value && typeof value === 'object') {
    let changed = false;
    const next: Record<string, unknown> = {};
    for (const [key, item] of Object.entries(value)) {
      next[key] = NOT_TEXT.has(key) ? item : localizeValue(item, createdAt, timeZone);
      if (next[key] !== item) changed = true;
    }
    return changed ? next as T : value;
  }
  return value;
}

// Option labels and descriptions as drawn. The `value` an answer sends is never touched.
export function localizeQuestionOptions<T extends { label?: unknown; description?: unknown }>(
  options: readonly T[], createdAt: string | undefined, timeZone?: string,
): T[] {
  const next = options.map((option) => {
    const label = typeof option?.label === 'string' ? localizeUtcInText(option.label, createdAt, timeZone) : option?.label;
    const description = typeof option?.description === 'string' ? localizeUtcInText(option.description, createdAt, timeZone) : option?.description;
    return label === option?.label && description === option?.description ? option : { ...option, label, description } as T;
  });
  return next.some((option, at) => option !== options[at]) ? next : options as T[];
}

// A parsed card with its deadline and the text of its blocks converted. Call it on the card
// `parseQuestionCard` returned: the reader's length limits apply to the words as delivered.
export function localizeQuestionCard(card: PentacleQuestionCard | null, createdAt: string | undefined, timeZone?: string): PentacleQuestionCard | null {
  if (!card) return card;
  const deadline = card.deadline === undefined ? undefined : localizeUtcInText(card.deadline, createdAt, timeZone);
  const blocks = card.blocks && localizeValue(card.blocks, createdAt, timeZone);
  const after = card.blocks_after && localizeValue(card.blocks_after, createdAt, timeZone);
  if (deadline === card.deadline && blocks === card.blocks && after === card.blocks_after) return card;
  return { ...card, ...(deadline === undefined ? {} : { deadline }), ...(blocks ? { blocks } : {}), ...(after ? { blocks_after: after } : {}) };
}
