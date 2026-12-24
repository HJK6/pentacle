'use strict';

// Host profiles are projected by the server from the same policy used by CLI.
function hostProfile(catalog, host, profile, provider) {
  return catalog?.host_profiles?.[host]?.[profile]?.[provider]
    || catalog?.profiles?.[profile]?.[provider] || null;
}

function buildSpawnRequest({ catalog, host, provider, model, effort, explicit = false, profile = 'desktop_manual', ...rest }) {
  const defaults = hostProfile(catalog, host, profile, provider);
  const chosenModel = model || defaults?.[0];
  const chosenEffort = effort || defaults?.[1];
  if (!chosenModel || !chosenEffort) throw new Error('Spawn defaults unavailable');
  return { hostId: host, provider, model: chosenModel, effort: chosenEffort,
    spawnProfile: profile, catalogVersion: catalog.catalog_version,
    resolutionSource: explicit ? 'explicit_override' : 'profile_default', ...rest };
}

function createSpawnIntentKeeper(mint = () => `spawn:${globalThis.crypto.randomUUID()}`) {
  let held = null;
  return {
    claim(request) {
      const signature = JSON.stringify(request);
      if (held && held.signature !== signature) throw new Error('Resolve the previous uncertain start before changing its selection');
      if (!held) held = { signature, key: mint() };
      return held.key;
    },
    settle(outcome) { if (outcome !== 'ambiguous') held = null; },
  };
}

function classifySpawnFailure(error) {
  const code = error?.code || error?.error_code || error?.errorCode;
  // Unrecognized errors can come from the transport after admission.
  if (error?.action_committed === true) return 'ambiguous';
  // Cursor admission refuses before anything starts.
  if (typeof code === 'string' && (code.startsWith('cursor_') || code === 'provider_executable_missing')) return 'rejected';
  return ['spawn_refused', 'unsupported_host', 'spawn_provider_unavailable', 'spawn_model_unsupported',
    'spawn_model_retired', 'spawn_effort_unsupported', 'spawn_pair_unsupported', 'spawn_profile_unknown',
    'spawn_request_invalid', 'spawn_schema_unsupported', 'spawn_catalog_version_conflict'].includes(code)
    ? 'rejected' : 'ambiguous';
}
// Rehydrate the original private draft. Never mint a replacement key on retry.
function buildDirectStart({ confirmed, requestId, host, provider, input, model, effort }) {
  if (confirmed !== true) return null;
  if (![requestId, host, provider, input].every(value => typeof value === 'string' && value.trim())) {
    throw new Error('A confirmed start needs the saved request ID, host, provider and first message');
  }
  return { type: 'thread_ledger.thread.direct.start', confirmed, request_id: requestId, host, provider, input,
    ...(model == null ? {} : { model }), ...(effort == null ? {} : { effort }) };
}

module.exports = { buildDirectStart, hostProfile, buildSpawnRequest, createSpawnIntentKeeper, classifySpawnFailure };
