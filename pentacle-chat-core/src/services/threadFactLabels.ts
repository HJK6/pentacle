/** One label map for saved facts and filing lines, shared by the event log and the chat. */
export const THREAD_FACT_LABELS = {
  objective: 'Objective set',
  decision: 'Decision',
  superseded: 'Superseded',
  scope: 'Scope set',
  spec_created: 'Spec created',
  spec_updated: 'Spec updated',
  goal_created: 'Goal created',
  goal_updated: 'Goal updated',
  lane_created: 'Lane created',
  lane_updated: 'Lane updated',
} as const;

export function threadFactLabel(fact: { readonly kind?: string; readonly active?: boolean }): string | undefined {
  if (fact.kind === 'objective') return THREAD_FACT_LABELS.objective;
  if (fact.kind === 'scope') return THREAD_FACT_LABELS.scope;
  if (fact.kind === 'decision') return fact.active === false ? THREAD_FACT_LABELS.superseded : THREAD_FACT_LABELS.decision;
  return undefined;
}

export function threadFilingLabel(item: { readonly kind: 'spec' | 'goal' | 'lane'; readonly created: boolean }): string {
  return THREAD_FACT_LABELS[`${item.kind}_${item.created ? 'created' : 'updated'}`];
}
