export type SpawnCatalog = {
  catalog_version: string;
  profiles?: Record<string, Record<string, readonly [string, string]>>;
  host_profiles?: Record<string, Record<string, Record<string, readonly [string, string]>>>;
};
export type SpawnRequest = {
  hostId: string; provider: string; model: string; effort: string;
  spawnProfile: string; catalogVersion: string; resolutionSource: 'profile_default' | 'explicit_override';
};
export function hostProfile(catalog: SpawnCatalog, host: string, profile: string, provider: string): readonly [string, string] | null;
export function buildSpawnRequest(input: { catalog: SpawnCatalog; host: string; provider: string; model?: string; effort?: string; explicit?: boolean; profile?: string }): SpawnRequest;
export function createSpawnIntentKeeper(mint?: () => string): {
  claim(request: object): string;
  settle(outcome: 'ambiguous' | 'rejected' | 'succeeded'): void;
};
export function classifySpawnFailure(error: unknown): 'ambiguous' | 'rejected';

type DirectChoice = { host: string; provider: string; input: string; model?: string; effort?: string };
export function buildDirectStart(draft: DirectChoice & { confirmed: boolean; requestId: string }):
  (DirectChoice & { type: 'thread_ledger.thread.direct.start'; confirmed: true; request_id: string }) | null;
