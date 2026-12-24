'use strict';
// Fixture wrapper mounts the same production composer with an injected store.
const { mountChat } = require('../../renderer/next/chat');
const { createDraftClaim } = require('../../renderer/next/draft_claim');
const mountThreadComposer = (host, options) => mountChat(host.ownerDocument.createElement('div')).composeLedger(host, options);
function mountThreadActionComposer(host, options) {
  const draftQueue = {
    claim: createDraftClaim,
    async load(threadId, outbox) { return { ...(await outbox.readDraftSnapshot(threadId)), failed: false }; },
    save: (threadId, text) => options.outbox.saveDraft(threadId, text),
  };
  return mountThreadComposer(host, { ...options, draftQueue });
}
module.exports = { mountThreadActionComposer, mountThreadComposer };
