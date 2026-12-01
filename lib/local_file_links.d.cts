export type { WebTranscriptDisplayBody, WebTranscriptDisplayInput, WebTranscriptLocalFileAction } from '../pentacle-chat-core/src/services/webTranscriptDisplay.cjs';

export function buildWebTranscriptDisplayBody(input: import('../pentacle-chat-core/src/services/webTranscriptDisplay.cjs').WebTranscriptDisplayInput): import('../pentacle-chat-core/src/services/webTranscriptDisplay.cjs').WebTranscriptDisplayBody;
export function resolveLinkedFilePath(destination: string): string | null;
export function extractRenderedAssistantFileAnchorTargets(text: string): string[];
export function extractRenderedPeerFileAnchorTargets(text: string): string[];
