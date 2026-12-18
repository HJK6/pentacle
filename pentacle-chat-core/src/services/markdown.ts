// Shared, platform-agnostic markdown parser for chat assistant prose.
//
// Why this lives in chat-core: the desktop renderer (HTML strings) and the
// mobile renderer (React-Native <Text>) must agree on how assistant markdown
// is interpreted. Putting the *parse* here — and leaving *rendering* to each
// platform — keeps a single source of truth for the grammar while honoring the
// drift-guard rule that chat-core must not import any DOM/RN platform API.
//
// Contract (IMPORTANT — escape-first safety):
//   `parseMarkdown` returns a token tree whose leaf text/value/href fields are
//   the RAW source substrings. It NEVER emits HTML. The platform renderer is
//   responsible for safety:
//     - desktop wraps every leaf string in escapeHtml() before innerHTML, so a
//       `<script>` payload can never be injected;
//     - mobile passes leaf strings to <Text>, which is inert by construction.
//   `href` on links is pre-filtered here to a safe-scheme allow-list; an unsafe
//   URL degrades to plain text (the link wrapper is dropped), so no renderer
//   ever receives a `javascript:` href.
//
// Scope (deliberately a small subset — NOT full CommonMark; see the hardening
// spec's Non-Goals). Supported:
//   block:  ATX headings (#..######), fenced code (```lang), unordered lists
//           (-,*,+), ordered lists (1. / 1)), thematic break (---,***,___),
//           GFM-style pipe tables, paragraphs (soft line breaks preserved as
//           hard breaks).
//   inline: **strong** / __strong__, *em* / _em_, `code`, [text](href).
// Intentionally unsupported (rendered literally): blockquotes, nested lists,
// reference links, images, setext headings, HTML passthrough.
//
// Reversibility: this is the `parseMarkdown` boundary. A future swap to a full
// CommonMark library would replace this file and keep the MdBlock/MdInline
// shape (or adapt the two renderers), without touching call sites elsewhere.

export type MdInline =
  | { type: 'text'; value: string }
  | { type: 'strong'; children: MdInline[] }
  | { type: 'em'; children: MdInline[] }
  | { type: 'code'; value: string }
  | { type: 'link'; href: string; children: MdInline[] }
  | { type: 'break' };

export type MdBlock =
  | { type: 'heading'; level: 1 | 2 | 3 | 4 | 5 | 6; children: MdInline[] }
  | { type: 'paragraph'; children: MdInline[] }
  | { type: 'code_block'; text: string; lang: string | null }
  | { type: 'list'; ordered: boolean; items: MdInline[][] }
  | {
      type: 'table';
      align: ('left' | 'center' | 'right' | null)[];
      header: MdInline[][];
      rows: MdInline[][][];
    }
  | { type: 'hr' };

const HEADING_RE = /^(#{1,6})\s+(.*)$/;
const FENCE_RE = /^```(.*)$/;
const HR_RE = /^(?:-{3,}|\*{3,}|_{3,})$/;
const UL_RE = /^[-*+]\s+(.*)$/;
const OL_RE = /^\d+[.)]\s+(.*)$/;
const TABLE_DELIMITER_RE = /^\s*:?-{1,}:?\s*$/;
const WINDOWS_PATH_RE = /^[a-z]:[\\/]/i;
const TRANSCRIPT_TREE_CHARS = /[─│┌┐└┘├┤┬┴┼━┃┏┓┗┛┣┫┳┻╋]/;
const TRANSCRIPT_NOISE_LABEL = /^(Explored|Ran|Viewed Image|Edited|Read|Search|Searched|Updated|Monitor|Waited for background terminal)$/i;

// Only these URL schemes (plus scheme-relative/relative/anchor) are allowed on
// a link href; anything else (notably `javascript:`/`data:`) degrades to text.
const SAFE_HREF_RE = /^(?:https?:\/\/|mailto:|\/|#|\.\.?\/|[^:]*$)/i;

function isListLine(trimmed: string): boolean {
  return UL_RE.test(trimmed) || OL_RE.test(trimmed);
}

function isOrderedLine(trimmed: string): boolean {
  return OL_RE.test(trimmed);
}

function isBlockStart(trimmed: string): boolean {
  return (
    FENCE_RE.test(trimmed) ||
    HEADING_RE.test(trimmed) ||
    HR_RE.test(trimmed) ||
    isListLine(trimmed)
  );
}

function safeHref(raw: string, angleDestination = false): string | null {
  let href = raw.trim().replace(/\\#/g, '%23').replace(/\\\?/g, '%3F');
  if (angleDestination) {
    href = href.replace(/\\([\\ ()<>])/g, '$1').replace(/ /g, '%20');
  } else {
    href = href.replace(/\\ /g, '%20').replace(/\\([\\()<>])/g, '$1');
  }
  if (!href) return null;
  // Reject any whitespace (newline/tab/space) — this also defeats
  // "java\nscript:"-style scheme obfuscation. Hyphens and other URL-legal
  // characters stay allowed; scheme legality is gated by SAFE_HREF_RE.
  if (/\s/.test(href)) return null;
  return SAFE_HREF_RE.test(href) || WINDOWS_PATH_RE.test(href) ? href : null;
}

function findUnescaped(src: string, delimiter: string, start: number): number {
  for (let i = start; i < src.length; i++) {
    if (src[i] === '\\') { i++; continue; }
    if (src[i] === delimiter) return i;
  }
  return -1;
}

// A bare destination may hold balanced parentheses (`/tmp/report(1).csv`), as in
// CommonMark. Without a balanced close it falls back to the first `)`.
function findBareDestinationClose(src: string, start: number): number {
  let depth = 0;
  for (let i = start; i < src.length; i++) {
    if (src[i] === '\\') { i++; continue; }
    if (src[i] === '(') depth++;
    else if (src[i] === ')') {
      if (depth === 0) return i;
      depth--;
    } else if (/\s/.test(src[i])) break;
  }
  return findUnescaped(src, ')', start);
}

function splitTableRow(line: string): string[] | null {
  const trimmed = line.trim();
  if (!trimmed.includes('|')) return null;
  let body = trimmed;
  if (body.startsWith('|')) body = body.slice(1);
  if (body.endsWith('|')) body = body.slice(0, -1);
  const cells = body.split('|').map((cell) => cell.trim());
  return cells.length > 0 ? cells : null;
}

function tableAlign(delimiter: string): 'left' | 'center' | 'right' | null {
  const trimmed = delimiter.trim();
  const left = trimmed.startsWith(':');
  const right = trimmed.endsWith(':');
  if (left && right) return 'center';
  if (left) return 'left';
  if (right) return 'right';
  return null;
}

function parseTableAt(lines: string[], index: number): { block: Extract<MdBlock, { type: 'table' }>; next: number } | null {
  if (index + 1 >= lines.length) return null;
  const headerCells = splitTableRow(lines[index]);
  const delimiterCells = splitTableRow(lines[index + 1]);
  if (!headerCells || !delimiterCells) return null;
  if (headerCells.length !== delimiterCells.length) return null;
  if (!delimiterCells.every((cell) => TABLE_DELIMITER_RE.test(cell))) return null;

  const align = delimiterCells.map(tableAlign);
  const rows: MdInline[][][] = [];
  let next = index + 2;
  while (next < lines.length) {
    const bodyCells = splitTableRow(lines[next]);
    if (!bodyCells || bodyCells.length !== headerCells.length) break;
    rows.push(bodyCells.map(parseInline));
    next++;
  }

  return {
    block: {
      type: 'table',
      align,
      header: headerCells.map(parseInline),
      rows,
    },
    next,
  };
}

// Parse inline markup within a single logical run of text. Single left-to-right
// pass; at each index we try the constructs in fixed precedence (code span →
// link → strong → em) so e.g. `*` inside a code span is never read as emphasis.
// Closing-delimiter lookups use indexOf (no backtracking regex) so input length
// bounds the work — no catastrophic-backtracking surface.
export function parseInline(src: string): MdInline[] {
  const out: MdInline[] = [];
  let textStart = 0;
  let i = 0;

  const flushText = (end: number): void => {
    if (end > textStart) out.push({ type: 'text', value: src.slice(textStart, end) });
  };

  while (i < src.length) {
    const c = src[i];

    // 1) inline code span: `...` (no nested backticks).
    if (c === '`') {
      const close = src.indexOf('`', i + 1);
      if (close > i + 1) {
        flushText(i);
        out.push({ type: 'code', value: src.slice(i + 1, close) });
        i = close + 1;
        textStart = i;
        continue;
      }
    }

    // 2) link: [text](href), including Codex angle destinations with spaces.
    if (c === '[') {
      const closeText = src.indexOf(']', i + 1);
      if (closeText > i && src[closeText + 1] === '(') {
        const destStart = closeText + 2;
        const angleDestination = src[destStart] === '<';
        const close = angleDestination
          ? findUnescaped(src, '>', destStart + 1)
          : findBareDestinationClose(src, destStart);
        const hasClose = close > destStart && (angleDestination ? src[close + 1] === ')' : true);
        if (hasClose) {
          const linkText = src.slice(i + 1, closeText);
          const rawHref = angleDestination ? src.slice(destStart + 1, close) : src.slice(destStart, close);
          const href = safeHref(rawHref, angleDestination);
          flushText(i);
          if (href) {
            out.push({ type: 'link', href, children: parseInline(linkText) });
          } else {
            // Unsafe/empty href — keep the visible text, drop the link.
            out.push(...parseInline(linkText));
          }
          i = close + (angleDestination ? 2 : 1);
          textStart = i;
          continue;
        }
      }
    }

    // 3) strong / em with `*` (intra-word allowed) or `_` (boundary-only, so
    //    snake_case identifiers are not mangled).
    if (c === '*' || c === '_') {
      const isUnderscore = c === '_';
      const prev = i > 0 ? src[i - 1] : '';
      const boundaryOk = !isUnderscore || !/\w/.test(prev);
      if (boundaryOk) {
        const isDouble = src[i + 1] === c;
        const marker = isDouble ? c + c : c;
        const start = i + marker.length;
        const close = src.indexOf(marker, start);
        if (close > start) {
          const after = src[close + marker.length] ?? '';
          const afterOk = !isUnderscore || !/\w/.test(after);
          const inner = src.slice(start, close);
          // Require non-empty, non-whitespace-only content.
          if (afterOk && inner.trim().length > 0) {
            flushText(i);
            const children = parseInline(inner);
            out.push(isDouble ? { type: 'strong', children } : { type: 'em', children });
            i = close + marker.length;
            textStart = i;
            continue;
          }
        }
      }
    }

    i++;
  }

  flushText(src.length);
  return out;
}

// Card composition uses this same token boundary before looking at blank lines
// or terminal annotations. An unterminated fence consumes the rest of the input.
export function readMarkdownFence(lines: string[], index: number): {
  block: Extract<MdBlock, { type: 'code_block' }>;
  next: number;
} | null {
  const fence = lines[index].trim().match(FENCE_RE);
  if (!fence) return null;
  let end = index + 1;
  while (end < lines.length && lines[end].trim() !== '```') end++;
  return {
    block: { type: 'code_block', text: lines.slice(index + 1, end).join('\n'), lang: fence[1].trim() || null },
    next: Math.min(end + 1, lines.length),
  };
}

// Keep user prose literal and let transcript cleanup skip complete or streaming code.
export function splitFencedText(text: string) {
  if (!text.includes('```')) return [{ source: text, code: null }];
  const lines = text.split('\n');
  const parts: { source: string; code: string | null }[] = [];
  let start = 0;
  for (let i = 0; i < lines.length;) {
    const fence = readMarkdownFence(lines, i);
    if (!fence) { i++; continue; }
    if (start < i) parts.push({ source: lines.slice(start, i).join('\n'), code: null });
    parts.push({ source: lines.slice(i, fence.next).join('\n'), code: fence.block.text });
    i = fence.next;
    start = i;
  }
  if (start < lines.length) parts.push({ source: lines.slice(start).join('\n'), code: null });
  return parts;
}

// Parse a prose chunk (possibly multi-line) into block tokens. The caller is
// expected to have already stripped the chat-specific non-prose lines (tool
// labels, tree-char logs, "Working (...)" noise, dividers) — markdown applies
// only to the remaining prose.
export function parseMarkdown(input: string): MdBlock[] {
  const lines = String(input ?? '').replace(/\r\n?/g, '\n').split('\n');
  const blocks: MdBlock[] = [];
  let i = 0;

  while (i < lines.length) {
    const trimmed = lines[i].trim();

    if (!trimmed) {
      i++;
      continue;
    }

    // Fenced code block.
    const fence = readMarkdownFence(lines, i);
    if (fence) {
      blocks.push(fence.block);
      i = fence.next;
      continue;
    }

    // ATX heading.
    const heading = trimmed.match(HEADING_RE);
    if (heading) {
      blocks.push({
        type: 'heading',
        level: heading[1].length as 1 | 2 | 3 | 4 | 5 | 6,
        children: parseInline(heading[2].trim()),
      });
      i++;
      continue;
    }

    // Thematic break (checked before lists so `***`/`---` aren't read as items).
    if (HR_RE.test(trimmed)) {
      blocks.push({ type: 'hr' });
      i++;
      continue;
    }

    // List (group consecutive items of the same ordered/unordered kind; one
    // level only — indentation/nesting is intentionally flattened).
    if (isListLine(trimmed)) {
      const ordered = isOrderedLine(trimmed);
      const items: MdInline[][] = [];
      while (i < lines.length) {
        const t = lines[i].trim();
        if (!isListLine(t) || isOrderedLine(t) !== ordered) break;
        const content = t.replace(ordered ? OL_RE : UL_RE, '$1');
        items.push(parseInline(content));
        i++;
      }
      blocks.push({ type: 'list', ordered, items });
      continue;
    }

    // GFM-style pipe table. Recognition is intentionally conservative: a
    // header row must be followed immediately by a same-width delimiter row.
    const table = parseTableAt(lines, i);
    if (table) {
      blocks.push(table.block);
      i = table.next;
      continue;
    }

    // Paragraph: gather consecutive non-blank, non-block-start lines. Soft line
    // breaks are preserved as explicit hard breaks (chat content is
    // line-oriented; collapsing to spaces would lose intent).
    const para: string[] = [];
    while (i < lines.length) {
      const t = lines[i].trim();
      if (!t || isBlockStart(t) || parseTableAt(lines, i)) break;
      para.push(t);
      i++;
    }
    const children: MdInline[] = [];
    para.forEach((line, idx) => {
      if (idx > 0) children.push({ type: 'break' });
      children.push(...parseInline(line));
    });
    blocks.push({ type: 'paragraph', children });
  }

  return blocks;
}

/**
 * Parse only the Markdown chunks that renderChatBody presents as assistant
 * prose. The Web renderer and server-side link verifier share these exact
 * blocks so a route can authorize only anchors the transcript can render.
 */
export function parseAssistantTranscriptMarkdown(input: string): MdBlock[][] {
  const raw = String(input ?? '');
  if (TRANSCRIPT_TREE_CHARS.test(raw)
      && !/^(Explored|Ran|Viewed Image|Edited|Read|Search|Searched|Updated|Monitor|Waited for background terminal)\n/i.test(raw)) return [];
  if (/^Ran ([^\n]+)(?:\n|$)/.test(raw)) return [];

  const blocks: MdBlock[][] = [];
  const lines = raw.split('\n');
  let inList = false;
  let prose: string[] = [];
  const flushProse = (): void => {
    if (!prose.length) return;
    const chunk = prose.join('\n').replace(/^\n+/, '').replace(/\n+$/, '');
    prose = [];
    if (chunk.trim()) blocks.push(parseMarkdown(chunk));
  };

  for (const line of lines) {
    const trimmed = line.trim();
    if (!trimmed) {
      if (inList) inList = false;
      else prose.push('');
      continue;
    }
    if (/^[•⎿]?\s*Working \([^)]*\).*\/ps to view.*\/stop to close/i.test(trimmed)) continue;
    if (/^[•⎿]?\s*Waiting for background terminal \([^)]*\).*\/ps to view.*\/stop to close/i.test(trimmed)) continue;
    if (/^Messages to be submitted after next tool call/i.test(trimmed)
        || /^[↳→]\s*/.test(trimmed)
        || /^[─━═-]{6,}$/.test(trimmed)
        || /worked for \d+/i.test(trimmed)
        || TRANSCRIPT_NOISE_LABEL.test(trimmed)) {
      flushProse();
      inList = false;
      continue;
    }
    if (/^[└├│]/.test(trimmed)) {
      flushProse();
      inList = true;
      continue;
    }
    prose.push(line);
  }

  flushProse();
  return blocks;
}
