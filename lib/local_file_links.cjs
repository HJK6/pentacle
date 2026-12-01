'use strict';

const INTERNAL_PATHS = [
  /^\/(?:api|designs?|design-media|forge|models|dashboards|assets|next|legacy)(?:\/|$)/i,
  /^\/#/,
];
const WINDOW_PATH = /^[a-z]:[\\/]/i;
const TREE_CHARS = /[─│┌┐└┘├┤┬┴┼━┃┏┓┗┛┣┫┳┻╋]/;
const NOISE_LABEL = /^(Explored|Ran|Viewed Image|Edited|Read|Search|Searched|Updated|Monitor|Waited for background terminal)$/i;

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
  const path = decodePath(raw);
  if (WINDOW_PATH.test(path)) {
    const drive = path[0].toLowerCase();
    const tail = path.slice(3).replace(/\\/g, '/');
    const mapped = `/mnt/${drive}/${tail}`;
    return INTERNAL_PATHS.some(pattern => pattern.test(mapped)) ? null : mapped;
  }
  if (!path.startsWith('/') || path.startsWith('//')) return null;
  if (INTERNAL_PATHS.some(pattern => pattern.test(path))) return null;
  return path;
}

function findUnescaped(text, needle, start) {
  for (let i = start; i < text.length; i++) {
    if (text[i] === '\\') { i++; continue; }
    if (text[i] === needle) return i;
  }
  return -1;
}

function safeDestination(destination, angle) {
  let href = String(destination || '').trim();
  if (angle) href = unescapeDestination(href).replace(/ /g, '%20');
  else href = href.replace(/\\ /g, '%20').replace(/\\([\\()<>])/g, '$1')
    .replace(/\\#/g, '%23').replace(/\\\?/g, '%3F');
  if (!href || /\s/.test(href)) return null;
  if (WINDOW_PATH.test(href)) return href;
  return /^(?:https?:\/\/|mailto:|\/|#|\.\.?\/|[^:]*$)/i.test(href) ? href : null;
}

function inlineFileLinks(source, result, externalLinksAsText = false) {
  let i = 0;
  while (i < source.length) {
    if (source[i] === '`') {
      const close = source.indexOf('`', i + 1);
      if (close > i + 1) { i = close + 1; continue; }
    }
    if (source[i] !== '[') { i++; continue; }
    const closeText = source.indexOf(']', i + 1);
    if (closeText <= i || source[closeText + 1] !== '(') { i++; continue; }
    const destStart = closeText + 2;
    const angle = source[destStart] === '<';
    let destination, end;
    if (angle) {
      const closeAngle = findUnescaped(source, '>', destStart + 1);
      if (closeAngle <= destStart || source[closeAngle + 1] !== ')') { i++; continue; }
      destination = source.slice(destStart + 1, closeAngle);
      end = closeAngle + 2;
    } else {
      const closeHref = findUnescaped(source, ')', destStart);
      if (closeHref <= destStart) { i++; continue; }
      destination = source.slice(destStart, closeHref);
      end = closeHref + 1;
    }
    const href = safeDestination(destination, angle);
    const linkText = source.slice(i + 1, closeText);
    const filePath = href && resolveLinkedFilePath(href);
    if (filePath) result.push(filePath);
    else if (!externalLinksAsText || !href) inlineFileLinks(linkText, result, externalLinksAsText);
    i = end;
  }
}

function splitTableRow(line) {
  const trimmed = line.trim();
  if (!trimmed.includes('|')) return null;
  let body = trimmed;
  if (body.startsWith('|')) body = body.slice(1);
  if (body.endsWith('|')) body = body.slice(0, -1);
  return body.split('|').map(cell => cell.trim());
}

function markdownBlockStart(line) {
  const trimmed = line.trim();
  return /^#{1,6}\s+/.test(trimmed)
    || /^(?:-{3,}|\*{3,}|_{3,})$/.test(trimmed)
    || /^[-*+]\s+/.test(trimmed)
    || /^\d+[.)]\s+/.test(trimmed);
}

function tableAt(lines, index) {
  // The renderer recognizes headings, thematic breaks and lists before tables.
  if (markdownBlockStart(lines[index])) return null;
  if (index + 1 >= lines.length) return null;
  const header = splitTableRow(lines[index]);
  const delimiter = splitTableRow(lines[index + 1]);
  if (!header || !delimiter || header.length !== delimiter.length
      || !delimiter.every(cell => /^:?-{1,}:?$/.test(cell))) return null;
  const rows = [header];
  let next = index + 2;
  while (next < lines.length) {
    const cells = splitTableRow(lines[next]);
    if (!cells || cells.length !== header.length) break;
    rows.push(cells);
    next++;
  }
  return { rows, next };
}

function flushProse(lines, result) {
  const chunk = lines.join('\n').replace(/^\n+/, '').replace(/\n+$/, '');
  if (!chunk.trim()) return;
  const sourceLines = chunk.replace(/\r\n?/g, '\n').split('\n');
  for (let i = 0; i < sourceLines.length;) {
    if (/^\s*```/.test(sourceLines[i])) {
      i++;
      while (i < sourceLines.length && sourceLines[i].trim() !== '```') i++;
      i++;
      continue;
    }
    const table = tableAt(sourceLines, i);
    if (table) {
      for (const row of table.rows) for (const cell of row) inlineFileLinks(cell, result);
      i = table.next;
      continue;
    }
    inlineFileLinks(sourceLines[i], result);
    i++;
  }
}

// Mirrors the transcript's assistant-block and prose filtering so the index is
// the ordinal among local-file anchors the renderer actually presents.
function extractRenderedAssistantFileLinks(text) {
  const result = [];
  const chunks = String(text || '').split(/\n{2,}/).map(chunk => chunk.replace(/^\s+/, ''))
    .filter(chunk => chunk.trim().length > 0);
  for (const chunk of chunks) {
    const lines = chunk.split('\n');
    const first = lines[0] || '';
    if (/^(Edited|Created|Added|Updated|Deleted) /.test(first) || first.startsWith('Ran ')) continue;
    if (TREE_CHARS.test(chunk) && !/^(Explored|Ran|Viewed Image|Edited|Read|Search|Searched|Updated|Monitor|Waited for background terminal)\n/i.test(chunk)) continue;
    if (/^Ran [^\n]+(?:\n|$)/.test(chunk)) continue;

    let prose = [];
    const flush = () => { flushProse(prose, result); prose = []; };
    for (const line of lines) {
      const trimmed = line.trim();
      if (!trimmed) { prose.push(''); continue; }
      if (/^[•⎿]?\s*Working \([^)]*\).*\/ps to view.*\/stop to close/i.test(trimmed)) continue;
      if (/^[•⎿]?\s*Waiting for background terminal \([^)]*\).*\/ps to view.*\/stop to close/i.test(trimmed)) continue;
      if (/^Messages to be submitted after next tool call/i.test(trimmed)
          || /^[↳→]\s*/.test(trimmed)
          || /^[─━═-]{6,}$/.test(trimmed)
          || /worked for \d+/i.test(trimmed)
          || NOISE_LABEL.test(trimmed)
          || /^[└├│]/.test(trimmed)) {
        flush();
        continue;
      }
      prose.push(line);
    }
    flush();
  }
  return result;
}

// Typed peer rows render their raw peer payload with parseMarkdown directly,
// without the assistant-specific tool/prose filtering above.
function extractRenderedPeerFileLinks(text) {
  const result = [];
  const lines = String(text || '').replace(/\r\n?/g, '\n').split('\n');
  for (let i = 0; i < lines.length;) {
    if (!lines[i].trim()) { i++; continue; }
    if (/^\s*```/.test(lines[i])) {
      i++;
      while (i < lines.length && lines[i].trim() !== '```') i++;
      i++;
      continue;
    }
    const table = tableAt(lines, i);
    if (table) {
      for (const row of table.rows) for (const cell of row) inlineFileLinks(cell, result, true);
      i = table.next;
      continue;
    }
    inlineFileLinks(lines[i], result, true);
    i++;
  }
  return result;
}

module.exports = { resolveLinkedFilePath, extractRenderedAssistantFileLinks, extractRenderedPeerFileLinks };
