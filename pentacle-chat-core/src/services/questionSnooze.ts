import type { PentacleAgentQuestionPayload } from '../types/pentacle';

type SnoozeField = Pick<PentacleAgentQuestionPayload, 'snoozed_until'>;
const hour = 60 * 60 * 1000;

export const QUESTION_SNOOZE_PRESETS = [
  { label: '1 hour', durationMs: hour },
  { label: '4 hours', durationMs: 4 * hour },
  { label: '1 day', durationMs: 24 * hour },
  { label: '3 days', durationMs: 3 * 24 * hour },
  { label: '1 week', durationMs: 7 * 24 * hour },
  { label: '30 days', durationMs: 30 * 24 * hour },
] as const;

export function questionSnoozeSupported(question: SnoozeField | null | undefined): boolean {
  return !!question && Object.hasOwn(question, 'snoozed_until');
}

export function futureQuestionSnooze(question: SnoozeField | null | undefined, now = Date.now()): string | null {
  const until = question?.snoozed_until;
  return typeof until === 'string' && Date.parse(until) > now ? until : null;
}

export function questionLaterMessage(questionId: string, title: string, text: string): string {
  return `Later for question ${questionId} "${title}": ${text.trim()}`;
}

export function questionLaterDraft(questionId: string, detail: string): string {
  return [`Discuss when to revisit question ${questionId}.`, detail.trim()].filter(Boolean).join(' ');
}
