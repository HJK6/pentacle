// Phase 4 (desktop_chat_ui_mobile_parity): shared-core transcript view renderer.
//
// This is the desktop transcript rendering path (Phase 7 cutover: the ONLY
// path). Given a `streamId` + a container element, it reads
// `window.PentacleChatStore.selectSessionDetail(streamId)` (the shared
// pentacle-chat-core chat-model selector) and renders the resulting
// `transcriptItems` into the desktop `slot-chat-*` DOM so `renderer/styles.css`
// supplies the base styles. Core disclosure metadata selects compact expandable
// tool and subagent surfaces; view options can add resolved durable answers.
//
// app.js delegates a slot's transcript rendering to
// `renderTranscriptTimelineHtml` (via window.PentacleChatView) unconditionally.
//
// displayRule -> DOM map:
//   bubble:user      -> <article.slot-chat-row.is-user><div.slot-chat-user-bubble> (text ESCAPED)
//   bubble:assistant -> <article.slot-chat-row><div.slot-chat-assistant-card> (parsed blocks, ESCAPED)
//   bubble:agent / tool disclosure -> compact preview and native details
//   activity:code-block -> exact preformatted code
//   other activity:* -> compact activity row (ESCAPED)
//   terminal:divider -> <div.slot-chat-terminal-divider>
//   system:compacted -> <div.slot-chat-compacted>
//   hidden:*         -> NOT rendered (the selector already drops these before
//                       they reach transcriptItems; we additionally guard here)
//   draft:composer   -> NOT rendered (drafts live outside the committed transcript)

import { createFileDownloads } from '../file_downloads';
import { createChatVideos, videoRoute } from '../chat_videos';
const fileDownloads = createFileDownloads({ fetchBlob: (key: string) => (globalThis as any).cc.chatFetchBlob(key) });
const chatVideos = createChatVideos({ fetchBlob: (key: string) => (globalThis as any).cc.chatFetchBlob(key) });
export function hydrateVideoAttachments(root: HTMLElement): void {
  chatVideos.hydrate(root);
}
export function hydrateFileAttachments(root: HTMLElement): Promise<void> {
  hydrateVideoAttachments(root);
  return fileDownloads.hydrate(root);
}

import type {
  PentacleSessionDetail,
  PentacleSendState,
  PentacleTranscriptItem,
  WebTranscriptDisplayBody,
  WebTranscriptBlock,
  WebTranscriptInline,
  WebTranscriptTextPart,
  ChatAttachment,
  ChatVideo,
  DesignLink,
} from 'pentacle-chat-core';
import { chatVideoAttachment, chatVideoDurationLabel, chatVideoSizeLabel, splitFencedText, buildDesignPath, isDesignLink, buildWebTranscriptDisplayBody, formatAssistantActivity, isDateOrRangeStartText, localizeUtcInText, parsePentacleQuestionAnswerText, interpretPentacleEvent, MESSAGE_DUTY_LABELS, parseSecretViewNotification } from 'pentacle-chat-core';
import { validVoiceMetadata } from './voice_metadata';

// Chrome colors are a DESKTOP concern (legacy `chat_ui_state.js#hostChrome`),
// not part of the shared core's host theme. app.js already computes chrome via
// `chatUi.hostChrome(...)` for the legacy path; it passes the same object in
// here so the new path is chromatically identical.
export type ViewChrome = {
  header: string;
  accent: string;
  surface: string;
  border: string;
  title: string;
};

export type TranscriptRenderOptions = {
  showTurnDuration?: boolean;
  streamId?: string;
  sessionGeneration?: string | null;
  allowReplies?: boolean;
  showDashboardLinks?: boolean;
  /** The page's catalog boards a generic dashboard link may draw as a card; any other id stays an ordinary message. */
  dashboardBoards?: readonly DashboardBoard[];
  pictureCards?: boolean;
  allowQueuedSendNow?: boolean;
  allowFailedDiscard?: boolean;
  resolvedQuestions?: readonly ResolvedQuestionRecord[];
  secretViewQuestions?: readonly unknown[];
  threadId?: string | null;
  assistantThreadLabels?: ReadonlyMap<string, AssistantThreadLabel>;
};

export type DashboardBoard = { id: string; name: string; kind: 'hosted-view' | 'web-adapter' | string };

type LocalFileLinkContext = {
  streamId: string;
  generation: string;
  daemonSeq: number;
};

function localFileRouteHref(context: LocalFileLinkContext, target: string): string {
  const query = new URLSearchParams({
    stream_id: context.streamId,
    generation: context.generation,
    seq: String(context.daemonSeq),
    target,
  });
  return `/api/chat/local-file?${query.toString()}`;
}

function webLocalFileContext(item: PentacleTranscriptItem, options: TranscriptRenderOptions): LocalFileLinkContext | null {
  if (typeof window === 'undefined' || !/^https?:$/.test(window.location.protocol)
      || item.isUser || !['ASSIST', 'ASSIST_TEXT', 'TELL'].includes(String(item.kind).toUpperCase())) return null;
  const streamId = String(options.streamId || '');
  const generation = String(options.sessionGeneration || '');
  const daemonSeq = item.daemonSeq;
  if (!streamId.includes(':')) return null;
  return { streamId, generation,
    daemonSeq: Number.isSafeInteger(daemonSeq) && Number(daemonSeq) > 0 ? Number(daemonSeq) : 0 };
}

export type ResolvedQuestionRecord = {
  notification_id?: string;
  state?: string;
  resolved_at?: string;
  resolution?: { at?: string };
  question?: {
    question_id?: string;
    state?: string;
    answered_at?: string;
    options?: { label?: string; value?: unknown }[];
    answer?: { selections?: unknown[]; text?: string; custom_text?: string; note?: string; value?: unknown; at?: string };
  };
};

// Durable answers can arrive without an event echo (including on reload).
// Interleave by immutable resolution time, then suppress only a matching identity.
export function withResolvedQuestionAnswers(items: readonly PentacleTranscriptItem[], records: readonly ResolvedQuestionRecord[] = []): PentacleTranscriptItem[] {
  const result = [...items];
  const echoed = new Set(items.filter(item => item.eventCase === 'agent-question-answer').map(item => item.notificationId));
  const seen = new Set<string>();
  const time = (record: ResolvedQuestionRecord) => record.resolved_at || record.question?.answered_at || record.resolution?.at || record.question?.answer?.at || '';
  const ordered = [...records].sort((a, b) => (Date.parse(time(a)) || Infinity) - (Date.parse(time(b)) || Infinity) || String(a.notification_id).localeCompare(String(b.notification_id)));
  for (const record of ordered) {
    const id = record.notification_id;
    const question = record.question;
    if ((question as { card?: { subkind?: string } } | undefined)?.card?.subkind === 'secret_view') continue;
    const answer = question?.answer;
    if (!id || !answer || echoed.has(id) || seen.has(id) || record.state === 'open' || question?.state === 'open') continue;
    seen.add(id);
    const values = answer.selections || (answer.value !== undefined ? [answer.value] : []);
    const selections = values.map(value => question?.options?.find(option => String(option.value) === String(value))?.label || String(value));
    const text = answer.custom_text || answer.text || '';
    if (!text && !selections.length) continue;
    const timestamp = time(record);
    const interpreted = interpretPentacleEvent({
      daemon_seq: Number.NaN, host: '', provider: '', stream_id: '', session_id: '', session_name: '', timestamp,
      kind: 'USER', text: JSON.stringify({ type: 'notification.answer', answer: { notification_id: id, text, selections, note: answer.note } }),
    });
    const row: PentacleTranscriptItem = {
      id: `answer:${id}:${question?.question_id || ''}`, timestamp, timestampLabel: '', label: interpreted.label,
      tone: interpreted.tone, provider: '', source: 'durable-question', text: interpreted.text,
      kind: 'USER', isUser: false, eventCase: interpreted.caseId, displayRule: interpreted.displayRule, notificationId: id,
    };
    const ms = Date.parse(timestamp);
    let at = Number.isFinite(ms) ? result.findIndex(item => Date.parse(item.timestamp || '') > ms) : -1;
    if (!Number.isFinite(ms)) {
      const ask = result.findIndex(item => item.notificationId === id);
      if (ask >= 0) at = ask + 1;
    }
    result.splice(at < 0 ? result.length : at, 0, row);
  }
  return result;
}

const DEFAULT_CHROME: ViewChrome = {
  header: '#101a16',
  accent: '#7ef0ba',
  surface: '#101a16',
  border: '#356150',
  title: 'Agent',
};

// Mirror of chat_ui_state.js#escapeHtml — escape ALL user-controlled text so a
// `<script>`-ish payload can never reach innerHTML un-escaped.
function escapeHtml(str: unknown): string {
  return String(str || '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

// These visual extras receive the already-authorized full-list projection.
// Source keys are resolved by the shared Chat reader before a quote is offered.
export type AssistantThreadLabel = { id: string; title: string; mark: string; hue: string; writable: boolean };
export type AssistantThreadQuote = { text: string; sourceKey: string };
const assistantLaneColors = new Map<string, string>(require('../../pentacle-chat-core/lane_hues.json').palette
  .map((lane: { key: string; hex: string }) => [lane.key, lane.hex]));

function assistantThreadColor(hue: string) {
  return assistantLaneColors.get(hue) || 'var(--dim)';
}

function assistantThreadMark(label: AssistantThreadLabel) {
  return `<svg class="assistant-thread-mark" viewBox="0 0 16 16" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="${escapeHtml(label.mark)}"/></svg>`;
}

function assistantThreadOpen(label: AssistantThreadLabel, text = '') {
  return `<button type="button" class="assistant-thread-open" data-assistant-thread-open="${escapeHtml(label.id)}" aria-label="${escapeHtml('Open thread ' + label.title)}" title="${escapeHtml(label.title)}" style="--assistant-thread-lane:${assistantThreadColor(label.hue)}">${assistantThreadMark(label)}${text ? `<span>${escapeHtml(text)}</span>` : ''}</button>`;
}

export function renderAssistantInputLabels(labels: readonly AssistantThreadLabel[], multiple = labels.length > 1, key?: string, state?: string): string {
  if (!labels.length) return '';
  return `<div class="assistant-thread-input-labels${multiple ? ' multiple' : ''}"${key ? ` data-chat-control-key="${escapeHtml(key)}"` : ''}>${labels.map(label => assistantThreadOpen(label, multiple ? '' : label.title)).join('')}${state ? `<span class="assistant-thread-state">· ${state}</span>` : ''}</div>`;
}

export function renderAssistantThreadReply(label: AssistantThreadLabel, quote: AssistantThreadQuote | null, bodyHtml: string, messageId = ''): string {
  const hasQuote = !!quote?.text.trim() && !!quote.sourceKey;
  const origin = hasQuote
    ? `${assistantThreadOpen(label)}<button type="button" class="assistant-thread-quote" data-assistant-thread-source="${escapeHtml(quote.sourceKey)}" title="${escapeHtml(quote.text)}" aria-label="${escapeHtml('Show original message in ' + label.title)}">“${escapeHtml(quote.text)}”</button>`
    : assistantThreadOpen(label, label.title);
  const reply = label.writable
    ? `<button type="button" class="assistant-thread-reply-action" data-assistant-thread-reply="${escapeHtml(label.id)}"${messageId ? ` data-assistant-thread-message="${escapeHtml(messageId)}"` : ''} aria-label="${escapeHtml('Reply in ' + label.title)}" title="${escapeHtml('Reply in ' + label.title)}"><svg width="15" height="15" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 3L2.5 6.5 6 10M2.5 6.5H9a4.5 4.5 0 0 1 4.5 4.5V13"/></svg></button>` : '';
  return `<div class="assistant-thread-reply" style="--assistant-thread-lane:${assistantThreadColor(label.hue)}"><div class="assistant-thread-reply-header">${origin}${reply}</div><div class="assistant-thread-reply-body">${bodyHtml}</div></div>`;
}

function renderCopyButton(text: string, label: string, className = ''): string {
  const classes = ['slot-chat-copy-btn', className].filter(Boolean).join(' ');
  return `<button type="button" class="${classes}" data-copy-text="${escapeHtml(text)}" aria-label="${escapeHtml(label)}">Copy</button>`;
}

// Mirror of chat_ui_state.js#splitActivityText: first line is the title, the
// rest is a clamped detail.
function splitActivityText(text: string): { title: string; detail: string } {
  const lines = String(text || '')
    .split('\n')
    .map((line) => line.trim())
    .filter(Boolean);
  const title = lines[0] || 'Activity';
  const detail = lines.slice(1).join('\n');
  return {
    title,
    detail: detail.length <= 220 ? detail : `${detail.slice(0, 217).trim()}...`,
  };
}

// Render a shared-core markdown inline token tree to escaped HTML. Every leaf
// (text / code value / link href) is escapeHtml'd here — the parser emits RAW
// substrings and never HTML, so this is the single escape boundary that keeps a
// `<script>` payload inert. Link hrefs are already safe-scheme filtered by the
// parser; we still escape the attribute value.
function inlinePlainText(nodes: WebTranscriptInline[]): string {
  return nodes.map((node) => {
    switch (node.type) {
      case 'text':
      case 'code':
        return node.value;
      case 'strong':
      case 'em':
      case 'link':
        return inlinePlainText(node.children);
      case 'break':
        return '\n';
      default:
        return '';
    }
  }).join('');
}

function markdownInlineSourceText(nodes: WebTranscriptInline[]): string {
  return nodes.map((node) => {
    switch (node.type) {
      case 'text': return node.value;
      case 'code': return `\`${node.value}\``;
      case 'strong': return `**${markdownInlineSourceText(node.children)}**`;
      case 'em': return `*${markdownInlineSourceText(node.children)}*`;
      case 'link': return `[${markdownInlineSourceText(node.children)}](${node.href})`;
      case 'break': return '\n';
      default: return '';
    }
  }).join('');
}

// `before` is the plain text that precedes these nodes on the same line (the
// caller's earlier siblings). A UTC time is localized with that context, so a
// date or range start in a neighbouring node (`Dec 15 at **02:00 UTC**`) is seen.
function renderMarkdownInlineHtml(
  nodes: WebTranscriptInline[],
  localFiles: LocalFileLinkContext | null = null,
  linkifyExternal = true,
  context?: string,
  before = '',
): string {
  let preceding = before;
  return nodes
    .map((node) => {
      const html = renderMarkdownInlineNodeHtml(node, localFiles, linkifyExternal, context, preceding);
      preceding = (preceding + inlinePlainText([node])).slice(-120);
      return html;
    })
    .join('');
}

function renderMarkdownInlineNodeHtml(
  node: WebTranscriptInline,
  localFiles: LocalFileLinkContext | null,
  linkifyExternal: boolean,
  context: string | undefined,
  before: string,
): string {
  const children = (nodes: WebTranscriptInline[]) => renderMarkdownInlineHtml(nodes, localFiles, linkifyExternal, context, before);
  switch (node.type) {
    case 'text':
      return escapeHtml(localizeUtcInText(node.value, context, undefined, before));
    case 'strong':
      return `<strong>${children(node.children)}</strong>`;
    case 'em':
      return `<em>${children(node.children)}</em>`;
    case 'code':
      return `<code class="slot-chat-md-icode">${escapeHtml(node.value)}</code>`;
    case 'link': {
      if (node.unavailableLocalFile && localFiles) {
        return `<span class="slot-chat-md-link is-file-unavailable" aria-disabled="true" title="File origin is unavailable">${children(node.children)}</span>`;
      }
      if (node.localFileAction && localFiles) {
        const label = children(node.children);
        if (!localFiles.streamId || !localFiles.generation || !localFiles.daemonSeq) {
          return `<span class="slot-chat-md-link is-file-unavailable" aria-disabled="true" title="File origin is unavailable">${label}</span>`;
        }
        return `<a class="slot-chat-md-link is-local-file" href="${escapeHtml(localFileRouteHref(localFiles, node.localFileAction.href))}" target="_blank" rel="noopener noreferrer">${label}</a>`;
      }
      if (!linkifyExternal) return escapeHtml(markdownInlineSourceText([node]));
      return `<a class="slot-chat-md-link" href="${escapeHtml(node.href)}" target="_blank" rel="noopener noreferrer">${children(node.children)}</a>`;
    }
    case 'break':
      return '<br>';
    default:
      return '';
  }
}

// Render shared-core markdown block tokens to desktop `slot-chat-*` HTML.
// Paragraphs reuse `.slot-chat-line` so prose looks identical to the pre-
// markdown renderer; headings/lists/code/hr get dedicated `.slot-chat-md-*`
// classes styled in renderer/styles.css.
function renderMarkdownBlocksHtml(
  blocks: WebTranscriptBlock[],
  localFiles: LocalFileLinkContext | null = null,
  linkifyExternal = true,
  context?: string,
): string {
  return blocks
    .map((block) => {
      switch (block.type) {
        case 'heading':
          return `<div class="slot-chat-md-heading slot-chat-md-h${block.level}">${renderMarkdownInlineHtml(block.children, localFiles, linkifyExternal, context)}</div>`;
        case 'paragraph':
          // The reference treats leading milestone words as metadata, while
          // the rest of the paragraph keeps the normal escaped markdown path.
          const first = block.children[0];
          const match = first?.type === 'text' ? /^(GATE|BLOCKER|DONE|REJECT)\s*[—–-]\s*/i.exec(first.value) : null;
          if (match && first?.type === 'text') {
            const status = match[1].toUpperCase();
            const children: WebTranscriptInline[] = [{ ...first, value: first.value.slice(match[0].length) }, ...block.children.slice(1)];
            return `<div class="slot-chat-line"><span class="slot-chat-v3-status is-${status.toLowerCase()}">${status}</span>${renderMarkdownInlineHtml(children, localFiles, linkifyExternal, context)}</div>`;
          }
          return `<div class="slot-chat-line">${renderMarkdownInlineHtml(block.children, localFiles, linkifyExternal, context)}</div>`;
        case 'code_block':
          return `<pre class="slot-chat-md-code"${block.lang ? ` data-lang="${escapeHtml(block.lang)}"` : ''}>${renderCopyButton(block.text, 'Copy code block', 'slot-chat-code-copy')}<code>${escapeHtml(block.text)}</code></pre>`;
        case 'list': {
          const tag = block.ordered ? 'ol' : 'ul';
          const items = block.items
            .map((item) => `<li>${renderMarkdownInlineHtml(item, localFiles, linkifyExternal, context)}</li>`)
            .join('');
          return `<${tag} class="slot-chat-md-list">${items}</${tag}>`;
        }
        case 'table': {
          const alignStyle = (idx: number) => {
            const align = block.align[idx];
            return align ? ` style="text-align:${align}"` : '';
          };
          // A cell reads the earlier cells of its row as text before it, joined by an en dash so an
          // unmarked range start in one cell is seen by the next. Only date-like cells and cells ending
          // in a bare clock are kept, so a long description between a date column and a time column
          // cannot push the date out of the 30-character lookback.
          const rowBefore = (row: WebTranscriptInline[][], idx: number) => row.slice(0, idx).map(inlinePlainText)
            .filter(isDateOrRangeStartText).map((text) => `${text} \u2013 `).join('').slice(-120);
          const header = block.header
            .map((cell, idx) => `<th${alignStyle(idx)}>${renderMarkdownInlineHtml(cell, localFiles, linkifyExternal, context, rowBefore(block.header, idx))}</th>`)
            .join('');
          // A cell showing 18 characters or fewer is short: a layout may keep it on one line.
          const cellHtml = (row: WebTranscriptInline[][]) => (cell: WebTranscriptInline[], idx: number) => {
            const inner = renderMarkdownInlineHtml(cell, localFiles, linkifyExternal, context, rowBefore(row, idx));
            const shown = inner.replace(/<[^>]*>/g, '').replace(/&[#\w]+;/g, '_').trim();
            return `<td${shown.length <= 18 ? ' class="is-short"' : ''}${alignStyle(idx)}>${inner}</td>`;
          };
          const rows = block.rows
            .map((row) => `<tr>${row.map(cellHtml(row)).join('')}</tr>`)
            .join('');
          return `<div class="slot-chat-md-table-wrap"><table class="slot-chat-md-table"><thead><tr>${header}</tr></thead><tbody>${rows}</tbody></table></div>`;
        }
        case 'hr':
          return '<hr class="slot-chat-md-hr">';
        default:
          return '';
      }
    })
    .join('');
}

// Assistant prose renderer. The chat-specific non-prose lines (suppressed
// `Working (...)` / `Waiting` noise, the `Messages to be submitted` annotation,
// `↳`/`→` pending bodies, `------`/`worked for` timing dividers, bare tool
// labels, and `└├│` tree-char log items) are still handled line-by-line exactly
// as before. The REMAINING prose lines (incl. their blank separators) are
// buffered and rendered through the shared markdown parser, so `## Done`,
// `**bold**`, lists, fenced code, etc. render formatted instead of literally.
function shouldShowTurnDuration(options: TranscriptRenderOptions = {}): boolean {
  return options.showTurnDuration === true;
}

function renderAssistantTextParts(parts: WebTranscriptTextPart[], localFiles: LocalFileLinkContext | null = null, context?: string): string {
  return parts.map(part => {
    switch (part.type) {
      case 'markdown': return renderMarkdownBlocksHtml(part.blocks, localFiles, true, context);
      case 'code': return renderCodeBody(part.text);
      case 'command-line': return `<div class="slot-chat-line">${escapeHtml(part.text)}</div>`;
      case 'pending-body': return `<div class="slot-chat-pending-body">${escapeHtml(part.text)}</div>`;
      case 'log-list': return `<div class="slot-chat-loglist">${part.lines.map(line => `<div class="slot-chat-logitem">${escapeHtml(line)}</div>`).join('')}</div>`;
      case 'annotation':
        if (part.kind === 'pending') return `<div class="slot-chat-annotation is-pending">${escapeHtml(part.text)}</div>`;
        if (part.kind === 'timing') return `<div class="slot-chat-annotation is-timing">${escapeHtml(part.text)}</div>`;
        return `<div class="slot-chat-annotation is-label">${escapeHtml(part.text)}</div>`;
      default: return '';
    }
  }).join('');
}

// B1 (chat_send_turn_lifecycle_batch2): the status line under an optimistic
// user bubble. "sending…" while unconfirmed; a failed/cancelled label on
// terminal non-delivery. Kept tiny + text-only (no fabricated timer per the
// operator's ask). Confirmed rows pass sendState undefined and render nothing.
const ACTIONABLE_ASSISTANT_STATES = new Set(['waiting_for_operator', 'waiting_for_dependency', 'uncertain', 'failed', 'cancelled']);

function renderUserSendStatus(sendState: PentacleSendState | 'sent' | 'approval-waiting' | 'not-delivered', optimisticId?: string, streamId?: string, allowSendNow = false, allowDiscard = false): string {
  const label = sendState === 'approval-waiting' ? 'Not delivered: approval prompt waiting' : sendState === 'not-delivered' ? 'Not delivered' : sendState === 'indeterminate' ? 'sending…' : sendState === 'sent' ? 'Sent' : sendState === 'queued'
    ? 'Queued'
    : sendState === 'sending'
      ? 'sending…'
      : sendState === 'cancelled'
        ? 'Cancelled'
        : 'Failed to send';
  const retry = sendState === 'failed' && optimisticId
    ? allowDiscard ? `<button type="button" class="slot-chat-send-retry" data-optimistic-id="${escapeHtml(optimisticId)}" aria-label="Retry sending"><svg width="12" height="12" viewBox="0 0 24 24" aria-hidden="true"><path d="M20 11a8 8 0 1 0-2.3 5.7M20 4v7h-7" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"/></svg></button><button type="button" class="slot-chat-send-discard" data-optimistic-id="${escapeHtml(optimisticId)}" aria-label="Cancel and delete"><svg width="12" height="12" viewBox="0 0 24 24" aria-hidden="true"><path d="M6 6l12 12M18 6L6 18" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round"/></svg></button>` : `<button type="button" class="slot-chat-send-retry" data-optimistic-id="${escapeHtml(optimisticId)}">Retry</button>`
    : '';
  const discardWaiting = sendState === 'approval-waiting' && allowDiscard && optimisticId
    ? `<button type="button" class="slot-chat-send-discard" data-optimistic-id="${escapeHtml(optimisticId)}" aria-label="Cancel and delete">×</button>` : '';
  const sendNow = sendState === 'queued' && allowSendNow && optimisticId && streamId
    ? `<button type="button" class="slot-chat-send-now" data-stream-id="${escapeHtml(streamId)}" data-optimistic-id="${escapeHtml(optimisticId)}">Send now</button>` : '';
  return `<div class="slot-chat-send-status is-${sendState}">${label}${retry}${discardWaiting}${sendNow}</div>`;
}

type RenderAttachment = ChatAttachment & {
  uri?: string;
  localUri?: string;
  name?: string;
  filename?: string;
  size?: number;
};

function attachmentImageSrc(attachment: RenderAttachment): string {
  return String(attachment.uri || attachment.localUri || '');
}

const videoPlayIcon = '<svg width="28" height="28" viewBox="0 0 24 24" aria-hidden="true"><path d="M8 5.5v13l10.5-6.5z" fill="currentColor"/></svg>';
const videoSaveIcon = '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 4v11M7 10.5l5 5 5-5M5 20h14"/></svg>';

// A film: its still with a play button, name, length, size and Save. The player
// is made on the first tap (renderer/chat_videos.js), never by this markup.
function renderVideoHtml(video: ChatVideo, index: number): string {
  const name = escapeHtml(video.filename);
  const ratio = `${video.width}/${video.height}`;
  return `<figure class="slot-chat-video" data-video-key="${escapeHtml(`${video.upload_id}:${index}`)}" data-video-id="${escapeHtml(video.upload_id)}" data-video-width="${video.width}" style="--video-ratio:${ratio}">
    <div class="slot-chat-video-frame" style="aspect-ratio:${ratio}">
      <img class="slot-chat-video-still" data-needs-blob="1" data-still-key="${escapeHtml(video.still.key)}" alt="">
      <button type="button" class="slot-chat-video-play" aria-label="Play ${name}">${videoPlayIcon}</button>
      <span class="slot-chat-video-status" role="status"></span>
    </div>
    <figcaption class="slot-chat-video-facts"><span class="slot-chat-video-name">${name}</span><span class="slot-chat-video-meta">${chatVideoDurationLabel(video.duration_ms)} · ${chatVideoSizeLabel(video.size)}</span><a class="slot-chat-video-save" href="${escapeHtml(videoRoute(video.upload_id))}?download=1" download="${name}" aria-label="Save ${name}">${videoSaveIcon}</a></figcaption>
  </figure>`;
}

function renderAttachmentHtml(attachment: RenderAttachment, index: number, pictureId?: string): string {
  const video = chatVideoAttachment(attachment);
  if (video) return renderVideoHtml(video, index);
  const src = attachmentImageSrc(attachment);
  const key = String(attachment.key || '');
  const name = pictureId ? String(attachment.filename || attachment.name || '').split(/[\\/]/).pop()?.replace(/[\u0000-\u001f\u007f]/g, '') : attachment.name;
  const alt = name || `Image attachment ${index + 1}`;
  const mime = String(attachment.mime || '').toLowerCase();
  const fileTypes = ['application/pdf', 'application/zip', 'model/3mf', 'model/stl', 'model/step', 'application/x-openscad'];
  const fileSize = Number(attachment.size ?? attachment.bytes);
  if (fileTypes.includes(mime) && /^[0-9a-f]{64}$/.test(key) && Number.isSafeInteger(fileSize) && fileSize > 0 && fileSize <= 25 * 1024 * 1024) {
    const name = String(attachment.filename || attachment.name || 'Attachment').split(/[\\/]/).pop()!.replace(/[\u0000-\u001f\u007f]/g, '') || 'Attachment';
    const size = fileSize;
    return `<div class="slot-chat-file-attachment"><a class="slot-chat-file-download" data-attachment-key="${escapeHtml(key)}" data-attachment-mime="${escapeHtml(mime)}"${Number.isSafeInteger(size) && size >= 0 ? ` data-attachment-size="${size}"` : ''} download="${escapeHtml(name)}" aria-disabled="true" tabindex="0">${escapeHtml(name)}</a> <span class="slot-chat-file-type">${escapeHtml(mime)}</span><span class="slot-chat-file-status" role="status">Loading file</span></div>`;
  }
  if (mime !== 'image/jpeg' && mime !== 'image/png') {
    return `<span class="slot-chat-media-unsupported" data-attachment-mime="${escapeHtml(mime)}">${escapeHtml(attachment.name || 'Unsupported attachment')} · unavailable preview</span>`;
  }
  const width = Number(attachment.width);
  const height = Number(attachment.height);
  const ratioStyle = Number.isFinite(width) && width > 0 && Number.isFinite(height) && height > 0
    ? ` style="aspect-ratio:${width}/${height}"`
    : '';
  return `<button type="button" class="slot-chat-media-button"${pictureId ? ` data-next-picture="${escapeHtml(pictureId)}" aria-pressed="false"` : ''}${src ? ` data-viewer-src="${escapeHtml(src)}"` : ''}${key ? ` data-attachment-key="${escapeHtml(key)}"` : ''} data-attachment-mime="${escapeHtml(attachment.mime || '')}" aria-label="${escapeHtml(alt)}"${ratioStyle}>
    <img class="slot-chat-media-img"${src ? ` src="${escapeHtml(src)}"` : ' data-needs-blob="1"'} alt="${escapeHtml(alt)}" loading="lazy">
    ${!src && key ? '<span class="slot-chat-media-loading">Loading image</span>' : ''}
  </button>`;
}

function renderAttachmentsHtml(attachments: RenderAttachment[] | undefined, pictureItem?: string): string {
  if (!Array.isArray(attachments) || attachments.length === 0) return '';
  return `<div class="slot-chat-media-grid">${attachments.map((attachment, index) => renderAttachmentHtml(attachment, index,
    pictureItem ? JSON.stringify([pictureItem, index, attachment.key || '']) : undefined)).join('')}</div>`;
}

function renderCodeBody(text: string): string {
  return `<pre class="slot-chat-md-code">${renderCopyButton(text, 'Copy code block', 'slot-chat-code-copy')}<code>${escapeHtml(text)}</code></pre>`;
}

function renderAnswerBody(text: string, context?: string): string {
  const answer = parsePentacleQuestionAnswerText(text);
  if (!answer) return splitFencedText(text).map(({ source, code }) =>
    code === null ? escapeHtml(localizeUtcInText(source, context, undefined, undefined, { dayWordBlocks: true })) : renderCodeBody(code)
  ).join('\n');
  return answer.items.map(item => `<section class="slot-chat-answer-item"><b>${escapeHtml(item.header)}</b><div>${escapeHtml(item.selectedLabels?.join(', ') || item.text || '')}</div>${item.note ? `<p class="slot-chat-answer-note">${escapeHtml(item.note)}</p>` : ''}</section>`).join('');
}

function disclosureKey(item: PentacleTranscriptItem, options: TranscriptRenderOptions, block = 'body'): string {
  return escapeHtml(JSON.stringify([options.streamId || '', item.id, block]));
}

function displayForItem(item: PentacleTranscriptItem, options: TranscriptRenderOptions): WebTranscriptDisplayBody {
  return buildWebTranscriptDisplayBody({
    ...item,
    disclosureText: item.disclosure?.expandedText,
    showTurnDuration: shouldShowTurnDuration(options),
  });
}

function renderPeerMarkdownBody(
  item: PentacleTranscriptItem,
  options: TranscriptRenderOptions,
  display: WebTranscriptDisplayBody,
): string | null {
  if (display.presentation !== 'peer-markdown') return null;
  const localFiles = webLocalFileContext(item, options);
  if (!localFiles) return null;
  const rendered = renderMarkdownBlocksHtml(display.blocks, localFiles, false);
  return `<div class="slot-chat-peer-markdown">${rendered}</div>`;
}

function renderDisclosure(item: PentacleTranscriptItem, options: TranscriptRenderOptions, display: WebTranscriptDisplayBody, label: string, expandedLabel: string): string {
  const disclosure = item.disclosure;
  const preview = disclosure?.previewText || item.text;
  const body = disclosure?.expandedText ?? item.text;
  const peerBody = renderPeerMarkdownBody(item, options, display);
  const heading = `<span class="slot-chat-disclosure-label">${escapeHtml(label)}</span><span class="slot-chat-disclosure-preview">${escapeHtml(preview)}</span>${disclosure?.previewTail ? `<span class="slot-chat-disclosure-tail">${escapeHtml(disclosure.previewTail)}</span>` : ''}`;
  return disclosure?.expandable
    ? `<details class="slot-chat-disclosure" data-disclosure-key="${disclosureKey(item, options)}"><summary aria-label="${escapeHtml(expandedLabel)}">${heading}</summary>${peerBody || renderCodeBody(body)}</details>`
    : peerBody
      ? `<div class="slot-chat-disclosure"><span class="slot-chat-disclosure-label">${escapeHtml(label)}</span>${peerBody}${renderCopyButton(body, 'Copy message', 'slot-chat-message-copy')}</div>`
      : `<div class="slot-chat-disclosure">${heading}${renderCopyButton(body, 'Copy message', 'slot-chat-message-copy')}</div>`;
}

function groupMembers(el: HTMLElement): string[] {
  try { return JSON.parse(el.dataset.groupMembers || '[]'); } catch { return []; }
}

const renderedTranscriptMarkup = new WeakMap<Node, string>();

// A film made on a tap is not part of the rendered markup. A row that redraws
// (new text, a status change) keeps the player node where it is, never detached,
// so the film plays on; everything around it takes the new markup.
const LIVE_VIDEO = '.slot-chat-video[data-video-live]';

function videoCard(root: ParentNode, key: string | undefined, idle = false): Element | undefined {
  return [...root.querySelectorAll<HTMLElement>('.slot-chat-video')]
    .find(card => card.dataset.videoKey === key && !(idle && card.hasAttribute('data-video-live')));
}

function childOf(root: Node, node: Node): Node {
  while (node.parentNode !== root) node = node.parentNode!;
  return node;
}

function replaceKeepingPlayers(before: Element, after: Element): void {
  const keep = new Map<Node, Element>();
  for (const player of before.querySelectorAll<HTMLElement>(LIVE_VIDEO)) {
    const slot = videoCard(after, player.dataset.videoKey);
    if (!slot) continue;
    const mine = childOf(before, player) as Element, theirs = childOf(after, slot);
    if (mine.nodeName === theirs.nodeName && !keep.has(theirs)) keep.set(theirs, mine);
  }
  if (!keep.size) { before.replaceChildren(...after.childNodes); return; }
  for (const [theirs, mine] of keep) {
    if (mine.matches(LIVE_VIDEO)) continue;
    const incoming = theirs as Element;
    for (const name of mine.getAttributeNames()) if (!incoming.hasAttribute(name)) mine.removeAttribute(name);
    for (const { name, value } of incoming.attributes) mine.setAttribute(name, value);
    replaceKeepingPlayers(mine, incoming);
  }
  const kept = new Set<Node>(keep.values());
  for (const node of [...before.childNodes]) if (!kept.has(node)) before.removeChild(node);
  let position = before.firstChild;
  for (const node of [...after.childNodes]) {
    const mine = keep.get(node);
    if (mine) { position = mine.nextSibling; continue; }
    before.insertBefore(node, position);
  }
}

// A row that was replaced whole hands its playing film to the same film's new
// card, in the same task, so the browser does not stop it.
function adoptPlayers(container: HTMLElement, players: HTMLElement[]): void {
  for (const player of players) {
    if (player.isConnected) continue;
    const slot = videoCard(container, player.dataset.videoKey, true);
    slot?.replaceWith(player);
  }
}

function transcriptChildKey(node: Node): string | null {
  if (node.nodeType !== 1) return null;
  const row = node as HTMLElement;
  if (row.dataset.transcriptKey) return row.dataset.transcriptKey;
  if (row.dataset.chatControlKey) return 'control:' + row.dataset.chatControlKey;
  if (row.classList.contains('slot-chat-v3-turn')) {
    const first = row.querySelector<HTMLElement>('[data-transcript-key]')?.dataset.transcriptKey;
    return first ? 'turn:' + first : null;
  }
  return null;
}

function uniqueTranscriptChildren(nodes: Node[]): Map<string, Node | null> {
  const rows = new Map<string, Node | null>();
  for (const child of nodes) {
    const key = transcriptChildKey(child);
    if (key) rows.set(key, rows.has(key) ? null : child);
  }
  return rows;
}

function reconcileTranscriptChildren(host: Node & ParentNode, next: Node & ParentNode): void {
  const incoming = [...next.childNodes];
  const previous = uniqueTranscriptChildren([...host.childNodes]);
  const expected = uniqueTranscriptChildren(incoming);
  let position = host.firstChild;
  for (const child of incoming) {
    const key = transcriptChildKey(child);
    const markup = child.nodeType === 1 ? (child as Element).outerHTML : child.nodeValue || '';
    const matched = key && expected.get(key) === child ? previous.get(key)
      : !key && position && !transcriptChildKey(position) && renderedTranscriptMarkup.get(position) === markup ? position : null;
    const current = matched?.nodeName === child.nodeName ? matched : null;
    const row = current ?? child;
    if (current && renderedTranscriptMarkup.get(current) !== markup) {
      if (current.nodeType === 1 && (current as Element).classList.contains('slot-chat-v3-turn')) {
        reconcileTranscriptChildren(current as Element, child as Element);
      } else if (current.nodeType === 1 && child.nodeType === 1) {
        const before = current as Element, after = child as Element;
        for (const name of before.getAttributeNames()) if (!after.hasAttribute(name)) before.removeAttribute(name);
        for (const { name, value } of after.attributes) before.setAttribute(name, value);
        replaceKeepingPlayers(before, after);
      }
    }
    renderedTranscriptMarkup.set(row, markup);
    if (row !== position) host.insertBefore(row, position);
    position = row.nextSibling;
  }
  while (position) {
    const following = position.nextSibling;
    host.removeChild(position);
    position = following;
  }
}

// The Web client's `full` and `unfull` control icons (renderer/next/entry.js).
const summaryIcon = (name: string, path: string, hidden = '') => `<svg class="is-${name}" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true"${hidden}><path d="${path}"/></svg>`;
const summaryIcons = summaryIcon('full', 'M4 9V4h5m6 0h5v5M20 15v5h-5M9 20H4v-5')
  + summaryIcon('unfull', 'M9 4v5H4m11-5v5h5M9 20v-5H4m11 5v-5h5', ' hidden=""');

function showOriginal(row: Element, original: boolean): void {
  row.classList.toggle('is-original', original);
  const flip = row.querySelector('[data-summary-flip]');
  flip?.setAttribute('aria-pressed', String(original));
  flip?.querySelector('.is-full')?.toggleAttribute('hidden', original);
  flip?.querySelector('.is-unfull')?.toggleAttribute('hidden', !original);
  row.querySelector('.slot-chat-summary-original')?.toggleAttribute('hidden', !original);
  row.querySelector('.slot-chat-summary-points')?.toggleAttribute('hidden', original);
  row.querySelector('.slot-chat-summary-tag')?.toggleAttribute('hidden', original);
}

function releaseHold(container: HTMLElement): void {
  if (!container.dataset.summaryHeld || container.querySelector('.slot-chat-row.is-original')) return;
  delete container.dataset.summaryHeld;
  container.style.justifyContent = '';
  container.style.paddingTop = '';
}

// The top of the pressed bubble stays where it is. A transcript shorter than
// its pane is aligned to the bottom, so it is held from the top while open.
function flipSummary(container: HTMLElement, row: HTMLElement, original: boolean): void {
  const scroller = container.parentElement;
  const top = () => row.getBoundingClientRect().top;
  const before = top();
  // A hidden control has no box, so measure from the first child that is drawn.
  const first = [...container.children].find(child => child.getClientRects().length) ?? row;
  const free = first.getBoundingClientRect().top - container.getBoundingClientRect().top;
  showOriginal(row, original);
  releaseHold(container);
  if (!scroller) return;
  scroller.scrollTop += top() - before;
  if (original && before - top() > 0.5) {
    container.dataset.summaryHeld = 'true';
    container.style.justifyContent = 'flex-start';
    container.style.paddingTop = `${free}px`;
    scroller.scrollTop += top() - before;
  }
}

const flipContainers = new WeakSet<HTMLElement>();
function bindSummaryFlips(container: HTMLElement): void {
  if (flipContainers.has(container)) return;
  flipContainers.add(container);
  container.addEventListener('click', event => {
    const flip = (event.target as Element).closest?.('[data-summary-flip]');
    const row = flip?.closest<HTMLElement>('.slot-chat-row');
    if (flip && row) flipSummary(container, row, flip.getAttribute('aria-pressed') !== 'true');
  });
}

// Keys survive same-stream HTML refreshes; a different stream has a separate namespace.
// A group is a run of consecutive items, so it also stays open while it shares a
// member with an open group, as items join at either end. A row opened on its own
// that has since joined a group opens that group too, so its text stays on screen.
export function replaceTranscriptHtml(container: HTMLElement, html: string): void {
  const opened = [...container.querySelectorAll<HTMLDetailsElement>('details[open][data-disclosure-key]')];
  const open = new Set(opened.map(el => el.dataset.disclosureKey));
  const alone = new Set(opened.filter(el => !el.parentElement?.closest('details')).map(el => el.dataset.disclosureKey));
  const members = new Set(opened.flatMap(groupMembers));
  const players = [...container.querySelectorAll<HTMLElement>(LIVE_VIDEO)];
  const originals = new Set([...container.querySelectorAll<HTMLElement>('.slot-chat-row.is-original')].map(el => el.dataset.transcriptKey));
  bindSummaryFlips(container);
  const template = container.ownerDocument.createElement('template');
  template.innerHTML = html;
  reconcileTranscriptChildren(container, template.content);
  adoptPlayers(container, players);
  for (const row of container.querySelectorAll<HTMLElement>('.slot-chat-row.is-summarized')) showOriginal(row, originals.has(row.dataset.transcriptKey));
  releaseHold(container);
  for (const el of container.querySelectorAll<HTMLDetailsElement>('details[data-disclosure-key]')) {
    el.open = open.has(el.dataset.disclosureKey) || groupMembers(el).some(member => members.has(member));
  }
  for (const el of container.querySelectorAll<HTMLDetailsElement>('details[open][data-disclosure-key]')) {
    if (!alone.has(el.dataset.disclosureKey)) continue;
    for (let group = el.parentElement?.closest('details'); group; group = group.parentElement?.closest('details')) group.open = true;
  }
}

function groupMembersAttr(items: PentacleTranscriptItem[], options: TranscriptRenderOptions): string {
  return escapeHtml(JSON.stringify(items.map(item => JSON.stringify([options.streamId || '', item.id]))));
}

const LANE_UPDATE_KIND_LABEL: Record<string, string> = {
  lane_started: 'Lane started',
  lane_completed: 'Completed',
  lane_blocked: 'Blocked',
  lane_unblocked: 'Unblocked',
  major_decision: 'Decision',
  milestone: 'Milestone',
};

// Typed lane-update card (spec_pentacle__first_class_work_lanes_2026_10 D6/D8). The daemon
// publishes it into the primary assistant's timeline; `summary` is also the event text, so clients that
// do not branch on publish_kind 'lane_update' still show the prose.
function renderLaneUpdateCard(update: NonNullable<PentacleTranscriptItem['laneUpdate']>, context?: string): string {
  const label = LANE_UPDATE_KIND_LABEL[update.kind] || update.kind;
  const title = update.title ? `<span class="lane-update-title">${escapeHtml(update.title)}</span>` : '';
  return `<article class="slot-chat-row slot-chat-lane-update is-${escapeHtml(update.kind)}" aria-label="${escapeHtml(`Lane update: ${label}`)}" data-copy-kind="message" data-lane-id="${escapeHtml(update.lane_id)}" data-update-id="${escapeHtml(update.update_id)}" data-update-kind="${escapeHtml(update.kind)}">
    <div class="lane-update-card">
      <div class="lane-update-head"><span class="lane-update-kind">${escapeHtml(label)}</span>${title}</div>
      <p class="lane-update-summary">${escapeHtml(localizeUtcInText(update.summary, context))}</p>
    </div>
  </article>`;
}

// Render ONE transcript item to an HTML string, mapping displayRule -> desktop
// DOM. Returns '' for items that must not produce a row (hidden:*, draft:*).
const designMark = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true"><rect x="4" y="4" width="7" height="7" rx="1.6"/><rect x="13" y="4" width="7" height="7" rx="1.6"/><rect x="4" y="13" width="7" height="7" rx="1.6"/><rect x="13" y="13" width="7" height="7" rx="1.6"/></svg>';

// The card a typed link draws: Design, or a catalog board this page's catalog can open.
function renderDashboardLink(item: PentacleTranscriptItem, options: TranscriptRenderOptions): string {
  const link = item.dashboardLink;
  if (!link) return '';
  if (isDesignLink(link)) return renderDesignLink(item, link);
  const board = options.dashboardBoards?.find(entry => entry.id === link.dashboard);
  if (!board || (board.kind !== 'hosted-view' && board.kind !== 'web-adapter') || (board.kind === 'hosted-view' && link.target)) return '';
  // The value is the dashboard slot the link opens, the target path included.
  const slot = (board.kind === 'web-adapter' ? 'adapter:' : 'hosted:') + board.id + (link.target ? '/' + link.target.path.join('/') : '');
  const button = `type="button" data-next-dashboard-link="${escapeHtml(slot)}" data-dashboard="${escapeHtml(board.id)}" aria-pressed="false"`;
  const png = item.attachments?.find(attachment => attachment.mime === 'image/png' && /^[0-9a-f]{64}$/.test(attachment.key));
  if (!png && !link.title) {
    return `<button class="next-design-preview next-design-chip" ${button}>${designMark}${escapeHtml(board.name)}</button>`;
  }
  const image = png
    ? `<span class="next-design-preview-image" hidden><img alt="" data-media="" data-png="${escapeHtml(png.key)}"></span>`
    : '';
  const title = link.title || item.text.trim() || board.name;
  const subtitle = link.subtitle ? board.name + ' · ' + link.subtitle : board.name;
  return `<button class="next-design-preview" ${button}>${image}<strong>${escapeHtml(title)}</strong><span class="next-design-preview-subtitle">${designMark}${escapeHtml(subtitle)}</span></button>`;
}

function renderDesignLink(item: PentacleTranscriptItem, link: DesignLink): string {
  const target = link.target && link.revision_id ? { ...link.target, revision_id: link.revision_id } : link.target;
  const path = buildDesignPath(target, 'workspace');
  if (!path) return '';
  const button = `type="button" data-next-design-link="${escapeHtml(path)}" data-next-dashboard-link="${escapeHtml('design:' + path)}" data-dashboard="design" aria-pressed="false"`;
  if (!link.target) {
    return `<button class="next-design-preview next-design-chip" ${button}>${designMark}Design</button>`;
  }
  const { project_id, design_id, view_id } = link.target;
  const media = link.revision_id &&
    `/design-media/${project_id}/${link.revision_id}/design-preview/${design_id}${view_id ? '/' + view_id : ''}`;
  const png = item.attachments?.find(attachment => attachment.mime === 'image/png' && /^[0-9a-f]{64}$/.test(attachment.key));
  const image = media || png
    ? `<span class="next-design-preview-image" hidden><img alt="" data-media="${escapeHtml(media || '')}" data-png="${escapeHtml(png?.key || '')}"></span>`
    : '';
  const title = link.title || item.text.trim() || 'Design';
  const subtitle = link.subtitle ? 'Design · ' + link.subtitle : 'Design';
  return `<button class="next-design-preview" ${button}>${image}<strong>${escapeHtml(title)}</strong><span class="next-design-preview-subtitle">${designMark}${escapeHtml(subtitle)}</span></button>`;
}

function renderTranscriptItemBodyHtml(
  item: PentacleTranscriptItem,
  chrome: ViewChrome,
  options: TranscriptRenderOptions,
  display: WebTranscriptDisplayBody,
): string {
  const rule = String(item.displayRule || '');

  if (item.secretView) {
    const { state, name } = item.secretView;
    const status = state === 'pending' ? 'Open Pentacle on your phone to see it.'
      : state === 'shown' ? 'Shown on your phone' : state === 'declined' ? 'Not shown'
        : state === 'failed' ? 'Could not get this secret. Nothing was shown.' : 'Expired';
    const done = state === 'shown' || state === 'declined';
    const icon = (path: string) => `<svg aria-hidden="true" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.8" viewBox="0 0 24 24"><path d="${path}"/></svg>`;
    const line = `<div data-view-status class="${done ? 'nq-done-label' : state === 'failed' ? 'nq-feedback-error' : 'sv-phone-line'}">${state === 'pending' ? icon('M6 2H18V22H6ZM10 19H14') : state === 'shown' ? icon('M4 12L10 18L20 6') : ''}${status}</div>`;
    return `<article class="slot-chat-row"><div class="slot-chat-secret-view next-question-card nq-inline${done ? ' is-sent' : ''}" aria-label="Secret"><div class="nq-form">
      <div class="nq-kind">${icon('M5 10H19V21H5ZM8 10V7a4 4 0 0 1 8 0V10')}SECRET</div>
      ${done ? line : '<p class="nq-title">See a secret</p>'}
      <dl class="nq-facts nq-secret-facts"><div><dt>AWS parameter</dt><dd><code class="nq-secret-name">${escapeHtml(name)}</code></dd></div></dl>
      ${done ? '' : line}</div></div></article>`;
  }

  // hidden:* / draft:composer never render. The shared selector already drops
  // hidden rows before they reach transcriptItems, but guard defensively so a
  // future selector change can't leak a row through this path.
  if (rule.startsWith('hidden:') || rule === 'draft:composer') return '';

  if (item.isUser || rule === 'bubble:user') {
    // B1 (chat_send_turn_lifecycle_batch2): an optimistic (client-origin) row
    // carries a sendState — show a "sending…" affordance while unconfirmed and
    // a failed/cancelled affordance on terminal non-delivery, instead of an
    // immediate "sent" bubble. A confirmed row (sendState undefined) renders as
    // an ordinary bubble, exactly as before.
    const sendState = item.sendState;
    const rowClass = sendState ? ` is-${sendState}` : '';
    const waiting = (item as PentacleTranscriptItem & { approvalPromptWaiting?: boolean }).approvalPromptWaiting === true;
    const receipt = waiting ? 'approval-waiting' : sendState === 'cancelled' || sendState === 'failed' || sendState === 'indeterminate'
      ? sendState : item.providerQueued ? 'queued' : item.receiptCaption || (sendState === 'queued' ? 'sending' : sendState);
    const invalidVoiceAnswers = item.voiceAnswersInvalid === true && sendState === 'failed';
    const droppedVoiceAnswers = item.voiceAnswersStatus?.state === 'dropped';
    const status = receipt && !invalidVoiceAnswers ? renderUserSendStatus(receipt, item.optimisticId, options.streamId, item.providerQueued === true && options.allowQueuedSendNow === true, options.allowFailedDiscard === true) : '';
    const plainVoice = invalidVoiceAnswers && item.optimisticId
      ? `<button type="button" data-question-voice-plain data-optimistic-id="${escapeHtml(item.optimisticId)}">Send as plain voice note</button>` : '';
    const voiceAnswersStatus = invalidVoiceAnswers || droppedVoiceAnswers
      ? `<div class="slot-chat-send-status${invalidVoiceAnswers ? ' is-failed' : ''}"><span data-voice-answers-status role="status">Couldn't attach questions</span>${plainVoice}</div>` : '';
    const count = item.voiceAnswersItemCount;
    const voiceAnswersCount = !item.text.trim() && !droppedVoiceAnswers && item.voiceAnswersInvalid !== true && typeof count === 'number' && Number.isSafeInteger(count) && count > 0
      ? `<div class="slot-chat-user-bubble" data-voice-answers-count role="status">ANSWERS ${count} QUESTIONS</div>` : '';
    // Progress and latency are shown by the slot working indicator; only a
    // pending operator action or a delivery failure is labelled per message.
    const activity = item.assistantActivity;
    const activityLabel = activity && ACTIONABLE_ASSISTANT_STATES.has(activity.response_state) ? formatAssistantActivity(activity) : '';
    const activityStatus = activityLabel ? `<div class="slot-chat-assistant-activity" role="status">${escapeHtml(activityLabel)}</div>` : '';

    const attachments = renderAttachmentsHtml((item as PentacleTranscriptItem & { attachments?: RenderAttachment[] }).attachments,
      options.pictureCards ? item.id : undefined);
    const voice = validVoiceMetadata((item as PentacleTranscriptItem & { voice?: unknown }).voice);
    const seconds = voice ? Math.floor(voice.duration_s) : 0;
    const duration = `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')}`;
    const voiceCaption = voice && item.text.trim() ? `<div class="slot-chat-voice-caption" aria-label="Transcribed from voice, ${duration}"><svg class="voice-mic-glyph" width="10" height="10" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="3" width="6" height="11" rx="3"/><path d="M5 11a7 7 0 0 0 14 0M12 18v3"/></svg><span>${duration}</span></div>` : '';
    if (item.summary && item.text.trim()) {
      const points = item.summary.text.split('\n').filter(line => line.trim())
        .map(line => `<li>${escapeHtml(localizeUtcInText(line, item.timestamp))}</li>`).join('');
      return `<article class="slot-chat-row is-user is-summarized${rowClass}" aria-label="User message" data-copy-kind="message"><button type="button" class="slot-chat-summary-flip" data-summary-flip="" aria-pressed="false" aria-label="Show original message" title="Show original message">${summaryIcons}</button><div class="slot-chat-summary-bubble">${attachments}<ul class="slot-chat-summary-points">${points}</ul><div class="slot-chat-user-bubble slot-chat-summary-original" hidden="">${renderAnswerBody(item.text, item.timestamp)}</div>${voiceCaption}${status}${voiceAnswersStatus}${activityStatus}</div><div class="slot-chat-summary-tag">Summarized</div>${renderCopyButton(item.text, 'Copy message', 'slot-chat-message-copy')}</article>`;
    }
    return `<article class="slot-chat-row is-user${rowClass}" aria-label="User message" data-copy-kind="message">${attachments}${item.text.trim() ? `<div class="slot-chat-user-bubble">${renderAnswerBody(item.text, item.timestamp)}</div>${renderCopyButton(item.text, 'Copy message', 'slot-chat-message-copy')}` : voiceAnswersCount}${voiceCaption}${status}${voiceAnswersStatus}${activityStatus}</article>`;
  }
  if (rule === 'terminal:divider' || rule === 'activity:turn-summary') {
    if (!shouldShowTurnDuration(options)) return '';
    return `<div class="slot-chat-terminal-divider${rule === 'activity:turn-summary' ? ' slot-chat-activity' : ''}" role="separator"><span></span><b>${escapeHtml(item.text)}</b><span></span></div>`;
  }
  if (rule === 'system:handoff') {
    return `<article class="slot-chat-row" aria-label="System handoff">${renderDisclosure(item, options, display, item.label, 'Show full handoff')}</article>`;
  }
  if (rule === 'system:compacted') {
    return `<article class="slot-chat-compacted" aria-label="Compacted transcript"><span>↘</span>${escapeHtml(item.text)}</article>`;
  }
  if (item.laneUpdate) return renderLaneUpdateCard(item.laneUpdate, item.timestamp);
  if (rule === 'bubble:agent' || item.tone === 'agent') {
    return `<article class="slot-chat-row is-agent" aria-label="${escapeHtml(`Subagent${item.label ? ` · ${item.label}` : ''}`)}">${renderDisclosure(item, options, display, `Subagent${item.label ? ` · ${item.label}` : ''}`, `Show full ${item.label || 'subagent'} output`)}</article>`;
  }
  if (item.tone === 'tool' && item.disclosure?.mode === 'collapsed-preview') {
    return `<article class="slot-chat-row is-tool" aria-label="Tool result">${renderDisclosure(item, options, display, 'Tool result', 'Show full tool result')}</article>`;
  }
  if (rule === 'activity:code-block') return `<article class="slot-chat-row" aria-label="Code block">${renderCodeBody(item.text)}</article>`;
  if (rule === 'activity:tool-batch') return `<article class="slot-chat-row" aria-label="Tool activity"><div class="slot-chat-activity"><span class="slot-chat-activity-dot"></span><span>${escapeHtml(item.text)}</span></div></article>`;
  if (rule.startsWith('activity:')) {
    const activity = splitActivityText(item.text);
    return `<article class="slot-chat-row" aria-label="${escapeHtml(activity.title)}"><div class="slot-chat-activity" style="--machine:${escapeHtml(chrome.accent)};--machine-surface:${escapeHtml(chrome.surface)};--machine-border:${escapeHtml(chrome.border)};">
      <span class="slot-chat-activity-dot"></span>
      <div class="slot-chat-activity-body">
        <b>${escapeHtml(activity.title)}</b>
        ${activity.detail ? `<p>${escapeHtml(activity.detail)}</p>` : ''}
      </div>
    </div></article>`;
  }
  if (item.dashboardLink && !options.showDashboardLinks && !item.text.trim() && !item.attachments?.length) return '';

  // bubble:assistant (and any unmapped fallback) -> assistant card.
  // An agent-authored image (the send_image path) rides as an assistant event
  // carrying attachments: render the same media button+img the operator's own
  // user-attachment bubble uses so whichever entry owns the viewer can
  // open images from either side of the chat.
  const assistantAttachments = (options.showDashboardLinks && renderDashboardLink(item, options)) ||
    renderAttachmentsHtml((item as PentacleTranscriptItem & { attachments?: RenderAttachment[] }).attachments,
      options.pictureCards ? item.id : undefined);
  const blocks = display.presentation === 'assistant-card' ? display.blocks : [];
  const localFiles = webLocalFileContext(item, options);
  const answerHtml = `<div class="slot-chat-assistant-card">
    ${blocks.map((block, index) => {
      if (block.type === 'edit') {
        return `<article class="slot-chat-file-card" aria-label="File ${escapeHtml(block.action)} ${escapeHtml(block.title)}" style="--machine:${escapeHtml(chrome.accent)};--machine-surface:${escapeHtml(chrome.surface)};--machine-border:${escapeHtml(chrome.border)};"><b>${escapeHtml(block.action)} ${escapeHtml(block.title)}</b>${block.meta ? `<p>${escapeHtml(block.meta)}</p>` : ''}${block.body ? `<details class="slot-chat-file-body" data-disclosure-key="${disclosureKey(item, options, String(index))}"><summary aria-label="Show file body"><span>File details</span><pre>${escapeHtml(block.body.split('\n').slice(0, 6).join('\n'))}</pre></summary>${renderCodeBody(block.body)}</details>` : ''}</article>`;
      }
      if (block.type === 'command') {
        return `<div class="slot-chat-command-card" style="--machine:${escapeHtml(chrome.accent)};--machine-surface:${escapeHtml(chrome.surface)};--machine-border:${escapeHtml(chrome.border)};"><b>${escapeHtml(block.command)}</b>${block.output ? `<pre>${escapeHtml(block.output)}</pre>` : ''}</div>`;
      }
      return renderAssistantTextParts(block.parts, localFiles, item.timestamp);
    }).join('')}${assistantAttachments}
  </div>`;
  const origin = item.threadOrigin;
  const label = origin?.direction === 'from' ? options.assistantThreadLabels?.get(origin.threadId) : undefined;
  const parent = origin?.direction === 'from' ? origin.parent : undefined;
  const quote = label && parent && parent.streamId === options.streamId && parent.messageId === item.replyToMessageId
    ? { text: parent.preview, sourceKey: JSON.stringify([parent.streamId, parent.messageId, parent.daemonSeq, label.id, item.messageId, item.daemonSeq]) } : null;
  return `<article class="slot-chat-row" data-copy-kind="message">${label ? renderAssistantThreadReply(label, quote, answerHtml, item.messageId) : answerHtml}${renderCopyButton(item.text, 'Copy message', 'slot-chat-message-copy')}</article>`;
}

export function renderTranscriptItemHtml(
  item: PentacleTranscriptItem,
  chrome: ViewChrome = DEFAULT_CHROME,
  options: TranscriptRenderOptions = {},
  display?: WebTranscriptDisplayBody,
): string {
  if (!item) return '';
  const body = display ?? displayForItem(item, options);
  if (body.presentation === 'answer') return renderAnswers([item], options);
  let html = renderTranscriptItemBodyHtml(item, chrome, options, body);
  if (!html) return '';
  // Assistant messages carry no Reply control: the assistant infers
  // conversational references, and pending questions keep their own cards.
  if (options.allowReplies && item.messageId && !item.pending && item.displayRule === 'bubble:user') {
    const reply = `<button type="button" class="slot-chat-reply-btn" data-reply-message-id="${escapeHtml(item.messageId)}"${item.replyToQuestionId ? ` data-reply-question-id="${escapeHtml(item.replyToQuestionId)}"` : ''} aria-label="Reply to message">Reply</button>`;
    html = html.replace(/<\/article>$/, `${reply}</article>`);
  }
  const response = item.assistantPublication?.responseState;
  const description = response === 'acknowledged' ? 'Acknowledgment' : response === 'final' ? 'Final reply' : undefined;
  const rendered = html.replace(/^(<(?:article|div)\b[^>]*)(>)/, (_match, open, close) =>
    `${open} data-transcript-key="${escapeHtml(JSON.stringify([options.streamId || '', item.id]))}"${item.timestamp ? ` title="${escapeHtml(item.timestamp)}"` : ''}${description ? ` aria-description="${description}"` : ''}${item.threadRequestId ? ` data-thread-request-id="${escapeHtml(item.threadRequestId)}"` : ''}${close}`);
  const origin = item.threadOrigin;
  const labels = item.isUser && origin?.direction === 'for' && options.assistantThreadLabels
    ? renderAssistantInputLabels(origin.threadIds.flatMap(id => {
      const label = options.assistantThreadLabels?.get(id); return label ? [label] : [];
    }), origin.threadIds.length > 1, JSON.stringify([options.streamId, item.id, 'assistant-labels']),
      item.duty && MESSAGE_DUTY_LABELS[item.duty.state]) : '';
  const note = item.threadSourceMissing ? 'Source unavailable' : item.threadPreview ? 'Preview' : '';
  return rendered + labels + (note ? `<div class="threads-entry-label">${note}</div>` : '');
}

type DisplayedRow = { item: PentacleTranscriptItem; display: WebTranscriptDisplayBody };

function isPeerRow(row: DisplayedRow): boolean {
  return row.display.presentation === 'peer-code' || row.display.presentation === 'peer-markdown';
}

function statusFromText(text: string): string {
  return /^(GATE|BLOCKER|DONE|REJECT)\s*[—–:-]/i.exec(text.trim())?.[1]?.toUpperCase() || '';
}

function exactTime(item: PentacleTranscriptItem): string {
  const time = Date.parse(item.timestamp || '');
  return Number.isFinite(time) ? new Date(time).toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' }) : (item.timestampLabel || '');
}

function renderSubagent({ item, display }: DisplayedRow, options: TranscriptRenderOptions): string {
  const status = statusFromText(item.text || '');
  const firstLine = (item.disclosure?.previewText || item.text || '').split('\n')[0].trim();
  const id = /v2-[a-z0-9]+/i.exec(item.label || item.text || '')?.[0] || item.label || 'Subagent';
  const key = escapeHtml(JSON.stringify([options.streamId || '', item.id, 'subagent']));
  const body = item.disclosure?.expandedText ?? item.text;
  const peerBody = renderPeerMarkdownBody(item, options, display);
  return `<details class="slot-chat-v3-subagent" data-disclosure-key="${key}" data-transcript-key="${escapeHtml(JSON.stringify([options.streamId || '', item.id]))}">
    <summary title="${escapeHtml(item.timestamp || '')}" aria-label="Show full subagent update ${escapeHtml(id)}">
      <span class="slot-chat-v3-dot is-${escapeHtml(status.toLowerCase() || 'neutral')}"></span>
      <span class="slot-chat-v3-agent-id">${escapeHtml(id)}</span>
      ${status ? `<span class="slot-chat-v3-agent-status is-${status.toLowerCase()}">${status}</span>` : ''}
      <span class="slot-chat-v3-agent-summary">${escapeHtml(localizeUtcInText(firstLine, item.timestamp))}</span>
      <time>${escapeHtml(exactTime(item))}</time><span class="slot-chat-v3-chevron" aria-hidden="true">›</span>
    </summary><div class="slot-chat-v3-subagent-body">${peerBody || `<pre>${escapeHtml(body)}</pre>`}${renderCopyButton(body, 'Copy message', 'slot-chat-message-copy')}</div>
  </details>`;
}

function renderSubagents(rows: DisplayedRow[], options: TranscriptRenderOptions): string {
  if (rows.length === 1) return renderSubagent(rows[0], options);
  const items = rows.map(row => row.item);
  const blockers = items.filter(item => statusFromText(item.text || '') === 'BLOCKER').length;
  const last = items[items.length - 1];
  const key = escapeHtml(JSON.stringify([options.streamId || '', items[0].id, 'subagent-group']));
  return `<details class="slot-chat-v3-subagent-group" data-disclosure-key="${key}" data-transcript-key="${key}" data-group-members="${groupMembersAttr(items, options)}">
    <summary title="${escapeHtml(last.timestamp || '')}" aria-label="Show ${items.length} subagent updates">
      <span class="slot-chat-v3-group-dots" aria-hidden="true">${items.slice(0, 3).map(item => `<i class="slot-chat-v3-dot is-${escapeHtml(statusFromText(item.text || '').toLowerCase() || 'neutral')}"></i>`).join('')}</span>
      <span>${items.length} subagent updates</span>${blockers ? `<span class="slot-chat-v3-blocker-count">${blockers} blocker${blockers === 1 ? '' : 's'}</span>` : ''}
      <time>${escapeHtml(exactTime(last))}</time><span class="slot-chat-v3-chevron" aria-hidden="true">›</span>
    </summary><div class="slot-chat-v3-subagent-group-body">${rows.map(row => renderSubagent(row, options)).join('')}</div>
  </details>`;
}

function renderAnswers(items: PentacleTranscriptItem[], options: TranscriptRenderOptions): string {
  const answers = items.flatMap(item => {
    const raw = item.text || '';
    if (item.notificationAnswerText !== undefined) {
      return [{ item, answer: item.notificationAnswerText, note: '', header: '' }];
    }
    const structured = parsePentacleQuestionAnswerText(raw);
    if (structured?.items?.length) return structured.items.map(part => ({
      item, answer: part.selectedLabels?.join(', ') || part.text || part.header,
      note: part.note || '', header: part.header,
    }));
    const [head, ...tail] = raw.split('\n');
    return [{ item, answer: head.replace(/^Operator answered:\s*/i, '').trim() || head.trim(), note: tail.join('\n').replace(/^\s*Note:\s*/i, '').trim(), header: '' }];
  });
  const key = escapeHtml(JSON.stringify([options.streamId || '', items[0].id, 'answers']));
  return `<details class="slot-chat-v3-answers" data-disclosure-key="${key}" data-transcript-key="${key}" data-group-members="${groupMembersAttr(items, options)}">
    <summary title="${escapeHtml(items[items.length - 1].timestamp || '')}" aria-label="Show ${answers.length} answered question${answers.length === 1 ? '' : 's'}">
      <span class="slot-chat-v3-answer-check" aria-hidden="true">✓</span><span>You answered ${answers.length} question${answers.length === 1 ? '' : 's'}</span>
      <span class="slot-chat-v3-chevron" aria-hidden="true">›</span>
    </summary><div class="slot-chat-v3-answer-body">${answers.map(({ item, answer, note, header }) => `<div class="slot-chat-v3-answer-entry" title="${escapeHtml(item.timestamp || '')}" data-transcript-key="${escapeHtml(JSON.stringify([options.streamId || '', item.id]))}">${header ? `<b>${escapeHtml(header)}</b>` : ''}<div${item.notificationAnswerText !== undefined ? ' class="slot-chat-v3-answer-text"' : ''}>${escapeHtml(answer)}</div>${note ? `<p>${escapeHtml(note)}</p>` : ''}${renderCopyButton(item.text, 'Copy message', 'slot-chat-message-copy')}</div>`).join('')}</div>
  </details>`;
}

// Build the full transcript timeline HTML for a session detail, mirroring
// chat_ui_state.js#renderTranscriptTimeline (per-minute timestamp dividers for
// non-user rows).
export function renderTranscriptTimelineHtml(
  detail: PentacleSessionDetail | null | undefined,
  chrome: ViewChrome = DEFAULT_CHROME,
  options: TranscriptRenderOptions = {},
): string {
  options = { ...options, streamId: detail?.streamId || options.streamId,
    sessionGeneration: detail?.sessionGeneration ?? options.sessionGeneration,
    allowQueuedSendNow: detail?.sessionKind !== 'assistant_composite' && options.allowQueuedSendNow !== false };
  const viewNotificationIds = new Set((options.secretViewQuestions || []).flatMap((record: any) =>
    record?.question?.card?.subkind === 'secret_view' && typeof record.notification_id === 'string' ? [record.notification_id] : []));
  const items = withResolvedQuestionAnswers(detail?.transcriptItems || [], options.resolvedQuestions)
    .filter(item => !(item.eventCase === 'agent-question-answer' && item.notificationId && viewNotificationIds.has(item.notificationId)));
  const seenViews = new Set<string>();
  for (const record of options.secretViewQuestions || []) {
    const view = parseSecretViewNotification(record, options.streamId || '', options.threadId, options.sessionGeneration);
    if (!view || seenViews.has(view.id)) continue;
    seenViews.add(view.id);
    const timestamp = new Date(view.createdAt * 1000).toISOString();
    const row: PentacleTranscriptItem = { id: `secret-view:${view.id}`, timestamp, timestampLabel: '', label: '', tone: 'assistant', provider: '', source: 'durable-question', text: '', kind: 'SYSTEM', isUser: false, eventCase: 'secret-view', displayRule: 'bubble:assistant', secretView: { name: view.name, state: view.state } };
    const at = items.findIndex(item => Date.parse(item.timestamp || '') > Date.parse(timestamp));
    items.splice(at < 0 ? items.length : at, 0, row);
  }
  if (!items.length) return '';
  const rows = items.map(item => ({ item, display: displayForItem(item, options) }));
  const output: string[] = [];
  const assistantTurn: string[] = [];
  const flushTurn = () => {
    if (assistantTurn.length) output.push(`<div class="slot-chat-v3-turn">${assistantTurn.splice(0).join('')}</div>`);
  };
  let lastTime = Number.NaN;
  for (let index = 0; index < rows.length; index++) {
    const row = rows[index];
    const { item, display } = row;
    const time = Date.parse(item.timestamp || '');
    if (Number.isFinite(time) && Number.isFinite(lastTime) && time - lastTime >= 5 * 60 * 1000) {
      flushTurn();
      output.push(`<div class="slot-chat-timestamp" role="separator" title="${escapeHtml(item.timestamp)}">${escapeHtml(exactTime(item))}</div>`);
    }
    if (display.presentation === 'answer') {
      flushTurn();
      const group = [item];
      while (rows[index + 1]?.display.presentation === 'answer') group.push(rows[++index].item);
      output.push(renderAnswers(group, options));
      lastTime = Date.parse(group[group.length - 1].timestamp || '');
      continue;
    }
    if (item.isUser) {
      flushTurn();
      output.push(renderTranscriptItemHtml(item, chrome, options, display));
    } else if (isPeerRow(row)) {
      const group = [row];
      while (index + 1 < rows.length && isPeerRow(rows[index + 1])) group.push(rows[++index]);
      assistantTurn.push(renderSubagents(group, options));
      lastTime = Date.parse(group[group.length - 1].item.timestamp || '');
      continue;
    } else {
      const html = renderTranscriptItemHtml(item, chrome, options, display);
      if (html) assistantTurn.push(html);
    }
    if (Number.isFinite(time)) lastTime = time;
  }
  flushTurn();
  return output.join('');
}

type StoreLike = {
  selectSessionDetail: (
    streamId: string,
    options?: { visibleCount?: number | 'all'; includeDraft?: boolean; [k: string]: unknown },
  ) => PentacleSessionDetail | null;
};

export type RenderStreamTranscriptOptions = {
  chrome?: ViewChrome;
  visibleCount?: number | 'all';
  includeDraft?: boolean;
  showTurnDuration?: boolean;
  /** Override the store (tests inject a controller); defaults to the global. */
  store?: StoreLike;
  /**
   * Optional empty-state HTML used when the stream has no transcript rows. When
   * omitted, the container is simply cleared (app.js owns the surrounding hero +
   * empty-state chrome for the live path).
   */
  emptyHtml?: string;
};

function resolveStore(explicit?: StoreLike): StoreLike | null {
  if (explicit) return explicit;
  const g = (typeof window !== 'undefined' ? (window as unknown as { PentacleChatStore?: StoreLike }) : undefined);
  return g?.PentacleChatStore ?? null;
}

// Render a stream's transcript into `container`, reading the detail from the
// shared store. Returns the rendered `PentacleSessionDetail` (or null when the
// stream is unknown). app.js can use the return to decide hero/empty chrome.
export function renderStreamTranscript(
  streamId: string,
  container: HTMLElement | null | undefined,
  options: RenderStreamTranscriptOptions = {},
): PentacleSessionDetail | null {
  if (!container) return null;
  const store = resolveStore(options.store);
  if (!store) {
    if (options.emptyHtml !== undefined) container.innerHTML = options.emptyHtml;
    return null;
  }
  const detail = store.selectSessionDetail(streamId, {
    visibleCount: options.visibleCount ?? 120,
    includeDraft: options.includeDraft ?? false,
  });
  const chrome = options.chrome || DEFAULT_CHROME;
  const html = renderTranscriptTimelineHtml(detail, chrome, { showTurnDuration: options.showTurnDuration });
  if (html) {
    replaceTranscriptHtml(container, html);
  } else if (options.emptyHtml !== undefined) {
    container.innerHTML = options.emptyHtml;
  } else {
    container.innerHTML = '';
  }
  return detail;
}

// ── Per-slot mount/unmount + version-gated subscription ─────────────
//
// A mount binds a `container` to a `streamId` and re-renders ONLY when THAT
// stream's `eventContentVersionByStream[streamId]` changes (so an unrelated
// stream's frame never re-renders this slot). The mount subscribes to the
// store; unmount unsubscribes. app.js drives `setStream`/`render` from its
// existing per-slot lifecycle.

type SubscribableStore = StoreLike & {
  subscribe: (listener: (state: unknown) => void) => () => void;
  getState: () => {
    eventContentVersionByStream?: Record<string, number>;
    // B1 (chat_send_turn_lifecycle_batch2): optimistic-send status transitions
    // (queued→dispatched→acked / failed / cancelled) mutate optimisticSends but
    // do NOT bump eventContentVersionByStream, so the re-render gate must also
    // factor in this stream's optimistic-send signature or a sendState change
    // would never repaint the mount.
    optimisticSends?: Record<string, { stream_id?: string; status?: string; turn_queued?: boolean }>;
  };
};

export type SlotMount = {
  setStream: (streamId: string | null, chrome?: ViewChrome) => void;
  render: () => PentacleSessionDetail | null;
  unmount: () => void;
};

function resolveSubscribableStore(explicit?: SubscribableStore): SubscribableStore | null {
  if (explicit) return explicit;
  const g = (typeof window !== 'undefined' ? (window as unknown as { PentacleChatStore?: SubscribableStore }) : undefined);
  return g?.PentacleChatStore ?? null;
}

// The per-stream re-render gate key: the event content-version PLUS a signature
// of this stream's optimistic-send statuses. A status-only transition (no new
// event) changes the signature so the mount repaints the row's sendState; an
// unrelated stream's frame never changes this stream's key.
function gateKeyForStream(store: SubscribableStore | null, streamId: string | null): string {
  if (!store || !streamId) return '∅';
  const state = store.getState();
  const version = state.eventContentVersionByStream?.[streamId] ?? 0;
  const sends = state.optimisticSends ?? {};
  const sig = Object.keys(sends)
    .filter((id) => sends[id]?.stream_id === streamId)
    .sort()
    // Include turn_queued: activateQueuedSend flips it true→false while leaving
    // status 'queued' (no content-version bump), so without it a queued→sending
    // transition would not repaint until the later dispatched status change.
    // provider_queued can land via the send bridge with no status change.
    .map((id) => `${id}:${sends[id]?.status ?? ''}:${sends[id]?.turn_queued ? 'q' : ''}${sends[id]?.provider_queued ? 'p' : ''}${(sends[id] as { approval_prompt_waiting?: boolean })?.approval_prompt_waiting ? 'a' : ''}`)
    .join(',');
  return `${version}|${sig}`;
}

export function mountSlotTranscript(
  container: HTMLElement,
  initialStreamId: string | null = null,
  options: { chrome?: ViewChrome; store?: SubscribableStore; visibleCount?: number | 'all'; includeDraft?: boolean; emptyHtml?: string; showTurnDuration?: boolean } = {},
): SlotMount {
  const store = resolveSubscribableStore(options.store);
  let streamId = initialStreamId;
  let chrome = options.chrome || DEFAULT_CHROME;
  let lastGate = '';

  const doRender = (): PentacleSessionDetail | null => {
    if (!streamId) {
      if (options.emptyHtml !== undefined) container.innerHTML = options.emptyHtml;
      else container.innerHTML = '';
      lastGate = '';
      return null;
    }
    lastGate = gateKeyForStream(store, streamId);
    return renderStreamTranscript(streamId, container, {
      chrome,
      store: store || undefined,
      visibleCount: options.visibleCount,
      includeDraft: options.includeDraft,
      emptyHtml: options.emptyHtml,
      showTurnDuration: options.showTurnDuration,
    });
  };

  const onState = () => {
    if (!streamId) return;
    const gate = gateKeyForStream(store, streamId);
    // Re-render ONLY when THIS stream's content version advanced OR one of its
    // optimistic sends changed status. Frames for other streams change neither
    // key, so unaffected slots do not re-render.
    if (gate === lastGate) return;
    doRender();
  };

  const unsubscribe = store ? store.subscribe(onState) : () => {};

  // Initial paint.
  doRender();

  return {
    setStream(nextStreamId, nextChrome) {
      streamId = nextStreamId;
      if (nextChrome) chrome = nextChrome;
      lastGate = ''; // force a render on stream switch
      doRender();
    },
    render() {
      // Forced render (e.g. chrome changed, view toggled on) regardless of
      // the gate. Resets the gate watermark to current.
      lastGate = gateKeyForStream(store, streamId);
      return renderStreamTranscript(streamId || '', container, {
        chrome,
        store: store || undefined,
        visibleCount: options.visibleCount,
        includeDraft: options.includeDraft,
        emptyHtml: options.emptyHtml,
        showTurnDuration: options.showTurnDuration,
      });
    },
    unmount() {
      unsubscribe();
    },
  };
}
