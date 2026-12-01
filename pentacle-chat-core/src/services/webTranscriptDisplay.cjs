'use strict';

// Pure transcript-body projection shared by the Web renderer and the Node
// local-file route. It returns the same card and Markdown nodes the renderer
// paints; only parser-created local-file nodes carry a route destination.
const { parseMarkdown } = require('./markdown.ts');

const INTERNAL_PATHS = [
  /^\/(?:api|designs?|design-media|forge|models|dashboards|assets|next|legacy)(?:\/|$)/i,
  /^\/#/,
];
const WINDOWS_PATH = /^[a-z]:[\\/]/i;
const TREE_CHARS = /[─│┌┐└┘├┤┬┴┼━┃┏┓┗┛┣┫┳┻╋]/;
const TRANSCRIPT_NOISE_LABEL = /^(Explored|Ran|Viewed Image|Edited|Read|Search|Searched|Updated|Monitor|Waited for background terminal)$/i;

function unescapeDestination(value) {
  return String(value || '').replace(/\\([\\ ()<>])/g, '$1').replace(/\\#/g, '%23').replace(/\\\?/g, '%3F');
}

function decodePath(value) {
  const unescaped = unescapeDestination(value).trim();
  try { return decodeURIComponent(unescaped); }
  catch { return unescaped; }
}

function hasUnescaped(value, delimiter) {
  for (let i = 0; i < value.length; i++) {
    if (value[i] === '\\') { i++; continue; }
    if (value[i] === delimiter) return true;
  }
  return false;
}

function resolveLinkedFilePath(destination) {
  const raw = String(destination || '').trim();
  if (!raw || raw.startsWith('#') || hasUnescaped(raw, '#') || hasUnescaped(raw, '?')) return null;
  const resolved = decodePath(raw);
  if (WINDOWS_PATH.test(resolved)) {
    const drive = resolved[0].toLowerCase();
    const tail = resolved.slice(3).replace(/\\/g, '/');
    const mapped = `/mnt/${drive}/${tail}`;
    return INTERNAL_PATHS.some(pattern => pattern.test(mapped)) ? null : mapped;
  }
  if (!resolved.startsWith('/') || resolved.startsWith('//')) return null;
  if (INTERNAL_PATHS.some(pattern => pattern.test(resolved))) return null;
  return resolved;
}

function summarizeCommandOutput(output) {
  if (!output) return '';
  const lines = String(output).split('\n').map(line => line.trimEnd());
  if (lines.length <= 3) return lines.join('\n').trim();
  const visible = lines.slice(0, 3).join('\n').trim();
  const hiddenCount = lines.length - 3;
  return `${visible}\n+${hiddenCount} more line${hiddenCount === 1 ? '' : 's'}`;
}

function parseAssistantBlocks(text) {
  return String(text || '')
    .split(/\n{2,}/)
    .map(chunk => chunk.trimStart())
    .filter(chunk => chunk.trim().length > 0)
    .map(chunk => {
      const lines = chunk.split('\n');
      const first = lines[0] || '';
      const rest = lines.slice(1).join('\n');
      if (/^(Edited|Created|Added|Updated|Deleted) /.test(first)) {
        const action = first.split(' ')[0];
        const match = first.match(/^\w+\s+(.+?)\s+\((.+)\)$/);
        return {
          type: 'edit', action, title: match?.[1] || first.replace(/^\w+\s+/, ''),
          meta: match?.[2] || '', body: rest,
        };
      }
      if (first.startsWith('Ran ')) {
        return {
          type: 'command', command: first.replace(/^Ran\s+/, ''),
          output: summarizeCommandOutput(rest.replace(/^└\s*/gm, '').trim()),
        };
      }
      return { type: 'text', text: chunk.trim() };
    });
}

function parseAssistantTextParts(text, showTurnDuration) {
  const raw = String(text || '');
  if (TREE_CHARS.test(raw) && !/^(Explored|Ran|Viewed Image|Edited|Read|Search|Searched|Updated|Monitor|Waited for background terminal)\n/i.test(raw)) {
    return [{ type: 'code', text: raw }];
  }
  const commandMatch = raw.match(/^Ran ([^\n]+)(?:\n|$)/);
  if (commandMatch) return [{ type: 'command-line', text: `Ran ${commandMatch[1]}` }];

  const parts = [];
  const lines = raw.split('\n');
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

    const destination = resolveLinkedFilePath(node.href);
    const drivePath = WINDOWS_PATH.test(node.href);
    if (destination !== null) {
      const action = { href: node.href, destination };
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

  if (input.hidden === true || input.isUser === true) {
    return { presentation: 'none', blocks: [], localFileActions: actions, hasUnavailableFile: false };
  }

  if (kind === 'TELL' && displayRule === 'bubble:agent' && tone === 'agent') {
    const body = input.disclosureText == null ? text : String(input.disclosureText);
    const blocks = decorateBlocks(parseMarkdown(body), false, actions, flags);
    return {
      presentation: actions.length || flags.hasUnavailableFile ? 'peer-markdown' : 'peer-code',
      text: body, blocks, localFileActions: actions, hasUnavailableFile: flags.hasUnavailableFile,
    };
  }

  if ((!kind || kind === 'ASSIST' || kind === 'ASSIST_TEXT')
      && displayRule === 'bubble:assistant' && (!tone || tone === 'assistant')) {
    const blocks = parseAssistantBlocks(text).map(block => {
      if (block.type !== 'text') return block;
      const parts = parseAssistantTextParts(block.text, input.showTurnDuration === true).map(part => (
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

  return { presentation: 'none', blocks: [], localFileActions: actions, hasUnavailableFile: false };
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
