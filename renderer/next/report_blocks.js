'use strict';

const { make } = require('./question_blocks');
const { isHttpUrl } = require('../report_render');

const numbers = new Intl.NumberFormat('en-US', { maximumFractionDigits: 2 });
const colours = ['var(--accent)', 'var(--rv-info)', 'var(--amber)', 'var(--stop)', 'var(--dim)', 'var(--faint)'];
const valueText = (n, unit) => numbers.format(n) + (unit ? ' ' + unit : '');
const textOf = run => typeof run === 'string' ? run : run.text || run.chip;

function runs(doc, parent, items) {
  for (const run of items) {
    const link = (run.type === 'link' || run.variant === 'link') && isHttpUrl(run.href);
    const chip = run.type === 'chip' || run.chip;
    const el = make(doc, link ? 'a' : run.type === 'code' ? 'code' : 'span', chip ? 'rv-chip' : '', parent, textOf(run));
    if (link) {
      el.href = run.href;
      el.target = '_blank';
      el.rel = 'noreferrer';
    }
  }
}

function fill(doc, parent, value, max) {
  const track = make(doc, 'span', 'rv-track', parent);
  make(doc, 'i', 'rv-fill', track).style.width = (max ? value / max * 100 : 0) + '%';
}

// Give each x position enough room for its widest label. Close series share an x
// coordinate, so stack their labels in value order without moving the points.
function lineChart(doc, parent, block) {
  const { labels, series, marks = [], unit } = block;
  const svg = (tag, attributes, content) => {
    const node = doc.createElementNS('http://www.w3.org/2000/svg', tag);
    for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, value);
    if (content != null) node.textContent = content;
    plot.append(node);
    return node;
  };
  const values = series.flatMap(s => s.values);
  const widthOf = text => [...text].reduce((w, c) => w + (c.codePointAt(0) > 255 ? 14 : 8), 0);
  const step = Math.max(56, ...labels.map(widthOf), ...values.map(n => widthOf(valueText(n, unit)))) + 12;
  const width = Math.max(360, labels.length * step, ...marks.map(m => widthOf(m.text) + 24));
  const top = 12 + marks.length * 18 + series.length * 16;
  const bottom = top + 145;
  const low = Math.min(...values, 0), high = Math.max(...values, 0);
  const x = at => step / 2 + at * (width - step) / (labels.length - 1);
  const y = n => bottom - (n - low) / (high - low || 1) * (bottom - top);
  const wrap = make(doc, 'div', 'rv-wide', parent);
  const plot = doc.createElementNS('http://www.w3.org/2000/svg', 'svg');
  plot.setAttribute('class', 'rv-line');
  plot.setAttribute('viewBox', `0 0 ${width} ${bottom + 30}`);
  plot.style.minWidth = Math.max(labels.length * step, ...marks.map(m => widthOf(m.text) + 24)) + 'px';
  wrap.append(plot);
  for (const level of [top, (top + bottom) / 2, bottom]) {
    svg('line', { x1: 0, x2: width, y1: level, y2: level, stroke: 'var(--line)' });
  }
  marks.forEach(({ at, text }, i) => {
    const left = Math.max(4, Math.min(x(at) + 5, width - widthOf(text) - 8));
    svg('line', { x1: x(at), x2: x(at), y1: 20 + 18 * i, y2: bottom, stroke: 'var(--amber)', 'stroke-dasharray': '3 4' });
    svg('text', { x: left, y: 14 + 18 * i, fill: 'var(--amber)' }, text);
  });
  const key = make(doc, 'div', 'rv-key', parent);
  series.forEach((s, i) => {
    make(doc, 'span', '', key, s.name).style.setProperty('--series', colours[i]);
    const points = s.values.map((v, j) => x(j) + ',' + y(v)).join(' ');
    svg('polyline', { points, fill: 'none', stroke: colours[i], 'stroke-width': 2, 'stroke-linejoin': 'round' });
  });
  labels.forEach((label, j) => {
    const axis = { x: x(j), 'text-anchor': 'middle' };
    svg('text', { ...axis, y: bottom + 21, fill: 'var(--dim)' }, label);
    let ceiling = bottom;
    const points = series.map((s, i) => ({ n: s.values[j], colour: colours[i] })).sort((a, b) => a.n - b.n);
    for (const { n, colour } of points) {
      ceiling = Math.min(ceiling, y(n) - 9);
      svg('circle', { cx: x(j), cy: y(n), r: 3, stroke: colour, 'stroke-width': 2, fill: 'var(--surface)' });
      svg('text', { ...axis, y: ceiling, fill: colour, class: 'rv-value' }, valueText(n, unit));
      ceiling -= 16;
    }
  });
}

function chart(doc, parent, block) {
  make(doc, 'h4', '', parent, block.title);
  if (block.kind === 'line') return lineChart(doc, parent, block);
  const rows = block.parts || block.rows;
  const total = rows.reduce((sum, r) => sum + r.value, 0);
  if (block.kind === 'split') {
    const strip = make(doc, 'div', 'rv-split', parent);
    const key = make(doc, 'div', 'rv-key', parent);
    rows.forEach(({ label, value }, i) => {
      const slice = make(doc, 'i', '', strip);
      slice.style.width = (value / total * 100) + '%';
      slice.style.background = colours[i];
      const part = make(doc, 'span', '', key, label + ' ' + valueText(value, block.unit));
      part.style.setProperty('--series', colours[i]);
    });
  } else {
    const bars = make(doc, 'div', 'rv-bar', parent);
    const max = Math.max(...rows.map(r => r.value));
    for (const { label, value } of rows) {
      make(doc, 'span', '', bars, label);
      fill(doc, bars, value, max);
      const num = make(doc, 'b', '', bars, valueText(value, block.unit));
      if (block.show_percent && total) make(doc, 'small', '', num, ' ' + Math.round(value / total * 100) + '%');
    }
  }
}

function table(doc, parent, block, { tables, redraw, part }) {
  const { columns, rows, column_types: types = [] } = block;
  if (!tables.has(block.id)) tables.set(block.id, { index: -1, all: false });
  const state = tables.get(block.id);
  const numeric = i => ['number', 'bar'].includes(types[i]);
  const text = cell => Array.isArray(cell) ? cell.map(textOf).join('') : cell?.text || '';
  const sorted = rows.map((row, index) => ({ row, index }));
  const col = state.index;
  const empty = cell => cell == null || (!numeric(col) && !text(cell));
  if (col !== -1) sorted.sort((a, b) => {
    const x = a.row[col], y = b.row[col];
    if (empty(x) || empty(y)) return Number(empty(x)) - Number(empty(y));
    const diff = numeric(col) ? x - y : text(x).localeCompare(text(y), 'en', { sensitivity: 'accent' });
    return state.desc ? -diff : diff;
  });
  const table = make(doc, 'table', '', make(doc, 'div', 'rv-wide', parent));
  const header = make(doc, 'tr', '', make(doc, 'thead', '', table));
  const maxima = columns.map((name, i) => {
    const th = make(doc, 'th', numeric(i) ? 'rv-num' : '', header);
    const button = make(doc, 'button', '', th, name);
    button.type = 'button';
    if (col === i) {
      th.setAttribute('aria-sort', state.desc ? 'descending' : 'ascending');
      button.append(state.desc ? ' ↓' : ' ↑');
    }
    button.onclick = () => { state.desc = col === i && !state.desc; state.index = i; redraw(); };
    return types[i] === 'bar' ? rows.reduce((max, row) => Math.max(max, row[i] ?? 0), 0) : 0;
  });
  const body = make(doc, 'tbody', '', table);
  for (const { row, index } of state.all ? sorted : sorted.slice(0, 20)) {
    const tr = make(doc, 'tr', '', body);
    row.forEach((cell, i) => {
      const td = make(doc, 'td', numeric(i) ? 'rv-num' : '', tr);
      if (cell == null) return;
      if (numeric(i)) {
        if (types[i] === 'bar') fill(doc, td, cell, maxima[i]);
        td.append(valueText(cell));
      } else if (types[i] === 'status') make(doc, 'span', 'rv-chip ' + (cell.tone || 'plain'), td, cell.text);
      else runs(doc, td, cell);
    });
    const after = make(doc, 'tr', 'rv-table-notes', body);
    const notes = make(doc, 'td', 'rv-notes', after);
    notes.colSpan = columns.length;
    part(tr, index, notes);
  }
  if (!state.all && rows.length > 20) {
    const more = make(doc, 'button', 'rv-more', parent, 'Show all');
    more.type = 'button';
    more.onclick = () => { state.all = true; redraw(); };
  }
}

function drawBlock(doc, parent, block, context) {
  switch (block.type) {
    case 'para': return runs(doc, parent, block.runs);
    case 'callout':
      parent.classList.add(block.kind);
      if (block.title) make(doc, 'strong', '', parent, block.title);
      return runs(doc, parent, block.runs);
    case 'list':
      block.items.forEach((item, i) => {
        const li = make(doc, 'div', 'rv-item', parent);
        make(doc, 'span', '', li, block.ordered ? (i + 1) + '.' : '•');
        runs(doc, make(doc, 'div', '', li), item);
        context.part(li, i);
      });
      break;
    case 'facts':
      block.rows.forEach((row, i) => {
        const line = make(doc, 'div', 'rv-fact', parent);
        make(doc, 'span', '', line, row.label);
        runs(doc, make(doc, 'div', '', line), row.runs);
        context.part(line, i);
      });
      break;
    case 'stats':
      for (const item of block.items) {
        const tile = make(doc, 'div', 'rv-stat', parent);
        make(doc, 'b', '', tile, item.value);
        if (item.delta) make(doc, 'span', item.delta_tone || 'plain', tile, item.delta);
        make(doc, 'small', '', tile, item.label);
      }
      break;
    case 'change':
      if (block.label) make(doc, 'span', '', parent, block.label);
      if (block.from) { make(doc, 's', '', parent, block.from); parent.append(' → '); }
      make(doc, 'b', '', parent, block.to);
      break;
    case 'table': return table(doc, parent, block, context);
    case 'chart': return chart(doc, parent, block);
  }
}

module.exports = { drawBlock };
