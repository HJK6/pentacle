'use strict';

const INTERNAL_PATHS = [
  /^\/(?:api|designs?|design-media|forge|models|dashboards|assets|next|legacy)(?:\/|$)/i,
  /^\/#/,
];
const WINDOW_PATH = /^[a-z]:[\\/]/i;
const { parseMarkdown, parseAssistantTranscriptMarkdown } = require('../pentacle-chat-core/src/services/markdown.ts');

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

function collectInlineTargets(nodes, result, linkifyExternal) {
  for (const node of nodes || []) {
    if (node.type === 'strong' || node.type === 'em') {
      collectInlineTargets(node.children, result, linkifyExternal);
    } else if (node.type === 'link') {
      if (resolveLinkedFilePath(node.href) !== null) {
        result.push(node.href);
        collectInlineTargets(node.children, result, linkifyExternal);
      } else if (linkifyExternal) {
        collectInlineTargets(node.children, result, linkifyExternal);
      }
    }
  }
}

function collectBlockTargets(blocks, result, linkifyExternal) {
  for (const block of blocks || []) {
    if (block.type === 'heading' || block.type === 'paragraph') {
      collectInlineTargets(block.children, result, linkifyExternal);
    } else if (block.type === 'list') {
      for (const item of block.items) collectInlineTargets(item, result, linkifyExternal);
    } else if (block.type === 'table') {
      for (const cell of block.header) collectInlineTargets(cell, result, linkifyExternal);
      for (const row of block.rows) for (const cell of row) collectInlineTargets(cell, result, linkifyExternal);
    }
  }
}

function extractRenderedAssistantFileAnchorTargets(text) {
  const result = [];
  for (const blocks of parseAssistantTranscriptMarkdown(String(text || ''))) {
    collectBlockTargets(blocks, result, true);
  }
  return result;
}

function extractRenderedPeerFileAnchorTargets(text) {
  const result = [];
  collectBlockTargets(parseMarkdown(String(text || '')), result, false);
  return result;
}

module.exports = {
  resolveLinkedFilePath,
  extractRenderedAssistantFileAnchorTargets,
  extractRenderedPeerFileAnchorTargets,
};
