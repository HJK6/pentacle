/** One label map for a saved thread fact, shared by the event log and the chat line. */
export const THREAD_FACT_LABELS = {
  objective: 'Objective set',
  decision: 'Decision',
  superseded: 'Superseded',
} as const;

export function threadFactLabel(fact: { readonly kind?: string; readonly active?: boolean }): string | undefined {
  if (fact.kind === 'objective') return THREAD_FACT_LABELS.objective;
  if (fact.kind === 'decision') return fact.active === false ? THREAD_FACT_LABELS.superseded : THREAD_FACT_LABELS.decision;
  return undefined;
}
