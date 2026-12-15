export type WebTranscriptLocalFileAction = {
  /** Complete Markdown destination shown by the transcript renderer. */
  href: string;
  /** Resolved path on the verified source host; never browser supplied. */
  destination: string;
  /** WSL drive mount for a drive-letter link; the reader requires it to be mounted. */
  mount?: string;
};

export type WebTranscriptInline =
  | { type: 'text'; value: string }
  | { type: 'strong' | 'em'; children: WebTranscriptInline[] }
  | { type: 'code'; value: string }
  | { type: 'break' }
  | {
      type: 'link'; href: string; children: WebTranscriptInline[];
      localFileAction?: WebTranscriptLocalFileAction;
      unavailableLocalFile?: true;
    };

export type WebTranscriptBlock =
  | { type: 'heading'; level: 1 | 2 | 3 | 4 | 5 | 6; children: WebTranscriptInline[] }
  | { type: 'paragraph'; children: WebTranscriptInline[] }
  | { type: 'code_block'; text: string; lang: string | null }
  | { type: 'list'; ordered: boolean; items: WebTranscriptInline[][] }
  | { type: 'table'; align: ('left' | 'center' | 'right' | null)[]; header: WebTranscriptInline[][]; rows: WebTranscriptInline[][][] }
  | { type: 'hr' };

export type WebTranscriptTextPart =
  | { type: 'markdown'; blocks: WebTranscriptBlock[] }
  | { type: 'code'; text: string }
  | { type: 'command-line'; text: string }
  | { type: 'annotation'; kind: 'pending' | 'timing' | 'label'; text: string }
  | { type: 'pending-body'; text: string }
  | { type: 'log-list'; lines: string[] };

export type WebTranscriptAssistantBlock =
  | { type: 'edit'; action: string; title: string; meta: string; body: string }
  | { type: 'command'; command: string; output: string }
  | { type: 'text'; text: string; parts: WebTranscriptTextPart[] };

export type WebTranscriptDisplayInput = {
  kind: string;
  text: string;
  displayRule: string;
  tone: string;
  eventCase?: string;
  laneUpdate?: unknown;
  isUser?: boolean;
  hidden?: boolean;
  disclosureText?: string;
  showTurnDuration?: boolean;
};

export type WebTranscriptDisplayBody =
  | { presentation: 'assistant-card'; blocks: WebTranscriptAssistantBlock[]; localFileActions: WebTranscriptLocalFileAction[]; hasUnavailableFile: boolean }
  | { presentation: 'peer-markdown'; text: string; blocks: WebTranscriptBlock[]; localFileActions: WebTranscriptLocalFileAction[]; hasUnavailableFile: boolean }
  | { presentation: 'peer-code'; text: string; blocks: WebTranscriptBlock[]; localFileActions: WebTranscriptLocalFileAction[]; hasUnavailableFile: boolean }
  | { presentation: 'answer' | 'none'; blocks: []; localFileActions: []; hasUnavailableFile: false };

export function buildWebTranscriptDisplayBody(input: WebTranscriptDisplayInput): WebTranscriptDisplayBody;
export function resolveLinkedFilePath(destination: string): string | null;
export function extractRenderedAssistantFileAnchorTargets(text: string): string[];
export function extractRenderedPeerFileAnchorTargets(text: string): string[];
