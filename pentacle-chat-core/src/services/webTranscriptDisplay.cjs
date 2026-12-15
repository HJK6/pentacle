'use strict';

// Pure transcript-body projection shared by the Web renderer and the Node
// local-file route. It returns the same card and Markdown nodes the renderer
// paints; only parser-created local-file nodes carry a route destination.
const { parseMarkdown, readMarkdownFence } = require('./markdown.ts');

const INTERNAL_PATHS = [
  /^\/(?:(?:login|cc)\/?)?$/i,
  /^\/(?:api|designs?|design-media|forge|models|dashboards|assets|next|legacy)(?:\/|$)/i,
  /^\/#/,
];
const WINDOWS_PATH = /^[a-z]:[\\/]/i;
const TREE_CHARS = /[─│┌┐└┘├┤┬┴┼━┃┏┓┗┛┣┫┳┻╋]/;
const TRANSCRIPT_NOISE_LABEL = /^(Explored|Ran|Viewed Image|Edited|Read|Search|Searched|Updated|Monitor|Waited for background terminal)$/i;

function unescapeDestination(value) {
  return String(value || '').replace(/\\([\\ ()<>])/g, '$1').replace(/\\#/g, '%23').replace(/\\\?/g, '%3F');
}

// Decodes each run of valid percent escapes; a literal `%` (as in `100% done`) stays as written.
function decodePath(value) {
  return unescapeDestination(value).trim().replace(/(?:%[0-9a-f]{2})+/gi, run => {
    try { return decodeURIComponent(run); }
    catch { return run; }
  });
}

function hasUnescaped(value, delimiter) {
  for (let i = 0; i < value.length; i++) {
    if (value[i] === '\\') { i++; continue; }
    if (value[i] === delimiter) return true;
  }
  return false;
}

// A drive-letter path keeps its drive mount so the reader can confirm the drive is
// actually mounted before reading under it.
function resolveLinkedFile(destination) {
  const raw = String(destination || '').trim();
  if (!raw || raw.startsWith('#') || hasUnescaped(raw, '#') || hasUnescaped(raw, '?')) return null;
  const resolved = decodePath(raw);
  if (WINDOWS_PATH.test(resolved)) {
    const mount = `/mnt/${resolved[0].toLowerCase()}`;
    const mapped = `${mount}/${resolved.slice(3).replace(/\\/g, '/')}`;
    return INTERNAL_PATHS.some(pattern => pattern.test(mapped)) ? null : { destination: mapped, mount };
  }
  if (!resolved.startsWith('/') || resolved.startsWith('//')) return null;
  if (INTERNAL_PATHS.some(pattern => pattern.test(resolved))) return null;
  return { destination: resolved };
}

function resolveLinkedFilePath(destination) {
  return resolveLinkedFile(destination)?.destination ?? null;
}

function summarizeCommandOutput(output) {
  if (!output) return '';
  const lines = String(output).split('\n').map(line => line.trimEnd());
  if (lines.length <= 3) return lines.join('\n').trim();
  const visible = lines.slice(0, 3).join('\n').trim();
  const hiddenCount = lines.length - 3;
  return `${visible}\n+${hiddenCount} more line${hiddenCount === 1 ? '' : 's'}`;
}

function parseAssistantBlocks(text, showTurnDuration) {
  const lines = text.replace(/\r\n?/g, '\n').split('\n');
  const blocks = [];
  let chunk = [];
  const flush = () => {
    if (!chunk.length) return;
    const raw = chunk.map(line => typeof line === 'string' ? line : line.source).join('\n').trimStart();
    if (!raw) { chunk = []; return; }
    const [first, ...rest] = raw.split('\n');
    if (/^(Edited|Created|Added|Updated|Deleted) /.test(first)) {
      const match = first.match(/^\w+\s+(.+?)\s+\((.+)\)$/);
      blocks.push({
        type: 'edit', action: first.split(' ')[0], title: match?.[1] || first.replace(/^\w+\s+/, ''),
        meta: match?.[2] || '', body: rest.join('\n'),
      });
    } else if (first.startsWith('Ran ')) {
      blocks.push({
        type: 'command', command: first.replace(/^Ran\s+/, ''),
        output: summarizeCommandOutput(rest.join('\n').replace(/^└\s*/gm, '').trim()),
      });
    } else {
      blocks.push({ type: 'text', text: raw.trim(), parts: parseAssistantTextParts(chunk, raw.trim(), showTurnDuration) });
    }
    chunk = [];
  };
  // Only lines outside a Markdown fence participate in card splitting and
  // transcript annotation handling. Cards that escape their bodies keep the source.
  for (let i = 0; i < lines.length;) {
    const fence = readMarkdownFence(lines, i);
    if (fence) {
      chunk.push({ source: lines.slice(i, fence.next).join('\n'), block: fence.block });
      i = fence.next;
    } else {
      const line = lines[i++];
      // The final empty split entry preserves the terminal LF in an edit body.
      if (line === '' && i < lines.length) flush();
      else chunk.push(line);
    }
  }
  flush();
  return blocks;
}

function parseAssistantTextParts(lines, raw, showTurnDuration) {
  if (lines.some(line => typeof line === 'string' && TREE_CHARS.test(line))
      && !/^(Explored|Ran|Viewed Image|Edited|Read|Search|Searched|Updated|Monitor|Waited for background terminal)\n/i.test(raw)) {
    return [{ type: 'code', text: raw }];
  }
  const commandMatch = raw.match(/^Ran ([^\n]+)(?:\n|$)/);
  if (commandMatch) return [{ type: 'command-line', text: `Ran ${commandMatch[1]}` }];

  const parts = [];
  let prose = [];
  let logList = null;
  const closeList = () => { logList = null; };
  const flushProse = () => {
    if (!prose.length) return;
    const chunk = prose.join('\n').replace(/^\n+/, '').replace(/\n+$/, '');
    prose = [];
    if (chunk.trim()) parts.push({ type: 'markdown', blocks: parseMarkdown(chunk) });
  };

  for (const line of lines) {
    if (typeof line !== 'string') {
      flushProse();
      closeList();
      parts.push({ type: 'markdown', blocks: [line.block] });
      continue;
    }
    const trimmed = line.trim();
    if (!trimmed) {
      if (logList) closeList();
      else prose.push('');
      continue;
    }
    if (/^[•⎿]?\s*Working \([^)]*\).*\/ps to view.*\/stop to close/i.test(trimmed)) continue;
    if (/^[•⎿]?\s*Waiting for background terminal \([^)]*\).*\/ps to view.*\/stop to close/i.test(trimmed)) continue;
    if (/^Messages to be submitted after next tool call/i.test(trimmed)) {
      flushProse(); closeList();
      parts.push({ type: 'annotation', kind: 'pending', text: 'Queued for next tool call' });
      continue;
    }
    if (/^[↳→]\s*/.test(trimmed)) {
      flushProse(); closeList();
      parts.push({ type: 'pending-body', text: trimmed.replace(/^[↳→]\s*/, '') });
      continue;
    }
    if (/^[─━═-]{6,}$/.test(trimmed) || /worked for \d+/i.test(trimmed)) {
      flushProse(); closeList();
      if (!showTurnDuration) continue;
      const label = trimmed.replace(/^[─━═-]+\s*/, '').replace(/\s*[─━═-]+$/, '');
      parts.push({ type: 'annotation', kind: 'timing', text: label });
      continue;
    }
    if (TRANSCRIPT_NOISE_LABEL.test(trimmed)) {
      flushProse(); closeList();
      parts.push({ type: 'annotation', kind: 'label', text: trimmed });
      continue;
    }
    if (/^[└├│]/.test(trimmed)) {
      flushProse();
      if (!logList) {
        logList = { type: 'log-list', lines: [] };
        parts.push(logList);
      }
      logList.lines.push(trimmed);
      continue;
    }
    prose.push(line);
  }
  flushProse();
  closeList();
  return parts;
}

function decorateInline(nodes, linkifyExternal, actions, flags) {
  return (nodes || []).map(node => {
    if (node.type === 'strong' || node.type === 'em') {
      return { ...node, children: decorateInline(node.children, linkifyExternal, actions, flags) };
    }
    if (node.type !== 'link') return node;

    const linked = resolveLinkedFile(node.href);
    const drivePath = WINDOWS_PATH.test(node.href);
    if (linked) {
      const action = { href: node.href, ...linked };
      actions.push(action);
      return { ...node, localFileAction: action,
        children: decorateInline(node.children, linkifyExternal, actions, flags) };
    }
    if (drivePath) {
      flags.hasUnavailableFile = true;
      return { ...node, unavailableLocalFile: true,
        children: decorateInline(node.children, linkifyExternal, actions, flags) };
    }
    if (linkifyExternal) {
      return { ...node, children: decorateInline(node.children, linkifyExternal, actions, flags) };
    }
    return node;
  });
}

function decorateBlocks(blocks, linkifyExternal, actions, flags) {
  return (blocks || []).map(block => {
    if (block.type === 'heading' || block.type === 'paragraph') {
      return { ...block, children: decorateInline(block.children, linkifyExternal, actions, flags) };
    }
    if (block.type === 'list') {
      return { ...block, items: block.items.map(item => decorateInline(item, linkifyExternal, actions, flags)) };
    }
    if (block.type === 'table') {
      return { ...block,
        header: block.header.map(cell => decorateInline(cell, linkifyExternal, actions, flags)),
        rows: block.rows.map(row => row.map(cell => decorateInline(cell, linkifyExternal, actions, flags))),
      };
    }
    return block;
  });
}

function buildWebTranscriptDisplayBody(input = {}) {
  const kind = String(input.kind || '').toUpperCase();
  const displayRule = String(input.displayRule || '');
  const tone = String(input.tone || '');
  const text = String(input.text || '');
  const actions = [];
  const flags = { hasUnavailableFile: false };

  const empty = { blocks: [], localFileActions: actions, hasUnavailableFile: false };
  if (input.hidden) return { presentation: 'none', ...empty };
  if (input.eventCase === 'agent-question-answer' || /^Operator answered:/i.test(text)) {
    return { presentation: 'answer', ...empty };
  }
  if (input.isUser) return { presentation: 'none', ...empty };

  if (displayRule === 'bubble:agent' || tone === 'agent') {
    const body = input.disclosureText == null ? text : String(input.disclosureText);
    if (kind !== 'TELL' || displayRule !== 'bubble:agent' || tone !== 'agent') {
      return { presentation: 'peer-code', text: body, ...empty };
    }
    const blocks = decorateBlocks(parseMarkdown(body), false, actions, flags);
    return {
      presentation: actions.length || flags.hasUnavailableFile ? 'peer-markdown' : 'peer-code',
      text: body, blocks, localFileActions: actions, hasUnavailableFile: flags.hasUnavailableFile,
    };
  }

  if (!input.laneUpdate && displayRule === 'bubble:assistant' && (!tone || tone === 'assistant')) {
    const fileAuthor = kind === 'ASSIST' || kind === 'ASSIST_TEXT';
    const blocks = parseAssistantBlocks(text, input.showTurnDuration === true).map(block => {
      if (!fileAuthor || block.type !== 'text') return block;
      const parts = block.parts.map(part => (
        part.type === 'markdown'
          ? { ...part, blocks: decorateBlocks(part.blocks, true, actions, flags) }
          : part
      ));
      return { ...block, parts };
    });
    return {
      presentation: 'assistant-card', blocks, localFileActions: actions,
      hasUnavailableFile: flags.hasUnavailableFile,
    };
  }

  return { presentation: 'none', ...empty };
}

function extractRenderedAssistantFileAnchorTargets(text) {
  return buildWebTranscriptDisplayBody({
    kind: 'ASSIST_TEXT', displayRule: 'bubble:assistant', tone: 'assistant', text,
  }).localFileActions.map(action => action.href);
}

function extractRenderedPeerFileAnchorTargets(text) {
  return buildWebTranscriptDisplayBody({
    kind: 'TELL', displayRule: 'bubble:agent', tone: 'agent', text, disclosureText: text,
  }).localFileActions.map(action => action.href);
}

module.exports = {
  buildWebTranscriptDisplayBody,
  resolveLinkedFilePath,
  extractRenderedAssistantFileAnchorTargets,
  extractRenderedPeerFileAnchorTargets,
};
