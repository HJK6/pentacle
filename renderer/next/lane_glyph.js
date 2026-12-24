'use strict';

const { fallback, icons, style } = require('../../pentacle-chat-core/lane_icons.json');

const GLYPHS = new Map(icons.map(icon => [icon.key, icon.glyph]));
const SVG_NS = 'http://www.w3.org/2000/svg';

/** One symbol of the shared table. A missing or unknown key draws the table's fallback, never letters. */
function laneGlyph(doc, icon) {
  const key = GLYPHS.has(icon) ? icon : fallback.key;
  const svg = doc.createElementNS(SVG_NS, 'svg');
  svg.setAttribute('viewBox', style.viewBox);
  svg.setAttribute('aria-hidden', 'true');
  svg.setAttribute('fill', style.fill);
  svg.setAttribute('stroke', 'currentColor');
  svg.setAttribute('stroke-width', String(style.stroke_width));
  svg.setAttribute('stroke-linecap', style.linecap);
  svg.setAttribute('stroke-linejoin', style.linejoin);
  for (const [type, attrs] of GLYPHS.get(key) || fallback.glyph) {
    const child = doc.createElementNS(SVG_NS, type);
    if (typeof attrs === 'string') child.setAttribute('d', attrs);
    else for (const [name, value] of Object.entries(attrs)) child.setAttribute(name, String(value));
    svg.appendChild(child);
  }
  return { key, svg };
}

/** A lane's symbol in its ring, for a heading. */
function renderLaneIcon(lane, doc = globalThis.document) {
  if (!doc) throw new TypeError('renderLaneIcon needs a document');
  const { key, svg } = laneGlyph(doc, lane?.icon);
  const ring = doc.createElement('span');
  ring.className = 'next-lane-icon-ring';
  ring.dataset.icon = key;
  ring.setAttribute('aria-hidden', 'true');
  ring.appendChild(svg);
  return ring;
}

module.exports = { laneGlyph, renderLaneIcon };
