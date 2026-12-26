'use strict';

// The details a typed card shows between its title and its answer area, one drawer per block type.
const SVG_NS = 'http://www.w3.org/2000/svg';

const ICONS = {
  approval: '<circle cx="12" cy="12" r="9"/><path d="M8 12.5l2.8 2.8L16 9.5"/>',
  decision: '<path d="M12 21v-7l-6-6V3M12 14l6-6V3"/>',
  action: '<path d="M13 2 5 13h6l-1 9 8-11h-6z"/>',
  input: '<path d="M4 20h16M6 16 16 6l3 3L9 19H6z"/>',
  check: '<path d="M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/>',
  review: '<rect x="3" y="4" width="18" height="13" rx="2"/><path d="M8 21h8M12 17v4"/>',
  chevron: '<path d="M9 5l7 7-7 7"/>',
  left: '<path d="M15 5l-7 7 7 7"/>',
  close: '<path d="M6 6l12 12M18 6 6 18"/>',
  ok: '<path d="M4.5 12.5l5 5 10-11"/>',
  out: '<path d="M14 4h6v6M20 4l-9 9M18 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h5"/>',
  warn: '<path d="M12 3 2 20h20zM12 10v4M12 17v.5"/>',
  clock: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
  box: '<rect x="4" y="4" width="16" height="16" rx="3"/>',
  expand: '<path d="M14 4h6v6M20 4l-7 7M10 20H4v-6M4 20l7-7"/>',
  bubble: '<path d="M21 12a8 8 0 0 1-11.6 7.1L4 20l1-4.6A8 8 0 1 1 21 12z"/>',
  up: '<path d="M12 19V6M6 11l6-6 6 6"/>',
  report: '<path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z"/><path d="M14 3v5h5M9 13h6M9 17h6"/>',
  lock: '<rect x="5" y="11" width="14" height="10" rx="2"/><path d="M8 11V8a4 4 0 0 1 8 0v3"/>',
  eye: '<path d="M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/>',
  eyeoff: '<path d="M3 3l18 18M10.6 5.1A10.8 10.8 0 0 1 12 5c6.4 0 10 7 10 7a17.6 17.6 0 0 1-3.2 4.1M6.5 6.6A17.3 17.3 0 0 0 2 12s3.6 7 10 7a10.3 10.3 0 0 0 4.3-.9M9.9 9.9a3 3 0 0 0 4.2 4.2"/>',
  mic: '<rect x="9" y="3" width="6" height="11" rx="3"/><path d="M5.5 11.5a6.5 6.5 0 0 0 13 0M12 18v3"/>',
};

function icon(doc, key, size = 16, stroke = 2) {
  const svg = doc.createElementNS(SVG_NS, 'svg');
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('width', String(size));
  svg.setAttribute('height', String(size));
  svg.setAttribute('fill', 'none');
  svg.setAttribute('stroke', 'currentColor');
  svg.setAttribute('stroke-width', String(stroke));
  svg.setAttribute('stroke-linecap', 'round');
  svg.setAttribute('stroke-linejoin', 'round');
  svg.setAttribute('aria-hidden', 'true');
  svg.innerHTML = ICONS[key] || '';
  return svg;
}

function make(doc, tag, className, parent, content) {
  const node = doc.createElement(tag);
  if (className) node.className = className;
  if (content !== undefined && content !== null) node.textContent = String(content);
  if (parent) parent.appendChild(node);
  return node;
}

const drawers = {
  amount(doc, block, parent) {
    const amount = make(doc, 'div', 'nq-amount', parent);
    make(doc, 'b', '', amount, block.value);
    make(doc, 'span', '', amount, block.caption);
  },
  facts(doc, block, parent) {
    const facts = make(doc, 'dl', 'nq-facts', parent);
    for (const row of block.rows) {
      const line = make(doc, 'div', '', facts);
      make(doc, 'dt', '', line, row.label);
      make(doc, 'dd', '', line, row.value);
    }
  },
  text(doc, block, parent) {
    const paragraph = make(doc, 'p', 'nq-text', parent);
    if (block.label) { make(doc, 'b', '', paragraph, block.label); paragraph.append(' '); }
    paragraph.append(block.text);
  },
  flag(doc, block, parent) {
    const flag = make(doc, 'div', 'nq-flag', parent);
    flag.appendChild(icon(doc, 'warn', 15));
    make(doc, 'span', '', flag, block.text);
  },
  meter(doc, block, parent) {
    const meter = make(doc, 'div', 'nq-meter', parent);
    const top = make(doc, 'div', 'nq-meter-top', meter);
    make(doc, 'b', '', top, `${block.value}%`);
    make(doc, 'span', '', top, block.caption);
    const track = make(doc, 'div', 'nq-meter-track', meter);
    track.setAttribute('role', 'img');
    track.setAttribute('aria-label', `${block.value}% used, cap ${block.cap}%${block.proposed !== undefined ? `, proposed ${block.proposed}%` : ''}`);
    make(doc, 'i', 'nq-meter-used', track).style.width = `${block.value}%`;
    make(doc, 'u', 'nq-meter-cap', track).style.left = `${block.cap}%`;
    if (block.proposed !== undefined) make(doc, 'u', 'nq-meter-proposed', track).style.left = `${block.proposed}%`;
    const key = make(doc, 'div', 'nq-meter-key', meter);
    make(doc, 'span', '', key, `Cap ${block.cap}%`);
    if (block.proposed !== undefined) make(doc, 'span', 'nq-meter-new', key, `Proposed ${block.proposed}%`);
  },
  steps(doc, block, parent) {
    const steps = make(doc, 'ol', 'nq-steps', parent);
    block.items.forEach((item, index) => {
      const line = make(doc, 'li', '', steps);
      make(doc, 'i', '', line, index + 1);
      line.append(item);
    });
  },
  list(doc, block, parent) {
    const list = make(doc, 'div', 'nq-list', parent);
    make(doc, 'span', 'nq-label', list, block.label);
    const items = make(doc, 'ul', block.style, list);
    for (const item of block.items) {
      const line = make(doc, 'li', '', items);
      if (block.style === 'check') line.appendChild(icon(doc, 'box', 14));
      else make(doc, 'i', '', line);
      line.append(item);
    }
  },
  link(doc, block, parent) {
    const link = make(doc, 'a', 'nq-link', parent);
    link.href = block.url;
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
    make(doc, 'span', '', link, block.label);
    link.appendChild(icon(doc, 'out', 14));
  },
  image(doc, block, parent, { pictures }) {
    const image = make(doc, 'div', 'nq-image', parent);
    image.appendChild(pictures.frame(block.blob, block.alt, 'nq-pic', { large: true }));
    const words = make(doc, 'div', '', image);
    if (block.title) make(doc, 'b', '', words, block.title);
    for (const line of block.lines || []) make(doc, 'span', '', words, line);
  },
  preview(doc, block, parent) {
    const preview = make(doc, 'div', 'nq-preview', parent);
    if (block.label) make(doc, 'span', 'nq-label', preview, block.label);
    const box = make(doc, 'div', 'nq-preview-box', preview);
    const head = make(doc, 'div', '', box);
    make(doc, 'b', '', head, block.title);
    if (block.meta) make(doc, 'time', '', head, block.meta);
    make(doc, 'p', '', box, block.body);
  },
};

function drawBlocks(doc, blocks, parent, env) {
  for (const block of blocks || []) drawers[block.type]?.(doc, block, parent, env);
}

module.exports = { drawBlocks, icon, make };
