'use strict';
// Fixture wrapper mounts the same production composer with an injected store.
const { mountThreadComposer } = require('../../renderer/next/thread_composer');
function mountThreadActionComposer(host, options) {
  const draftQueue = {
    async load(threadId, outbox) { return { ...(await outbox.readDraftSnapshot(threadId)), failed: false }; },
    save: (threadId, text) => options.outbox.saveDraft(threadId, text),
  };
  return mountThreadComposer(host, { ...options, draftQueue });
}
module.exports = { mountThreadActionComposer };
