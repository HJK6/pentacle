'use strict';

// Compatibility entry point for the Web renderer and focused route tests. The
// display-body computation in chat-core owns link parsing and classification.
const display = require('../pentacle-chat-core/src/services/webTranscriptDisplay.cjs');

module.exports = {
  buildWebTranscriptDisplayBody: display.buildWebTranscriptDisplayBody,
  resolveLinkedFilePath: display.resolveLinkedFilePath,
  extractRenderedAssistantFileAnchorTargets: display.extractRenderedAssistantFileAnchorTargets,
  extractRenderedPeerFileAnchorTargets: display.extractRenderedPeerFileAnchorTargets,
};
