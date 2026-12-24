'use strict';

// The mark of an objective, shared by the chat's event line and the Status log row.
function objectiveMark(doc) {
  const svg = (tag, attrs) => {
    const element = doc.createElementNS('http://www.w3.org/2000/svg', tag);
    for (const [name, value] of Object.entries(attrs)) element.setAttribute(name, String(value));
    return element;
  };
  const mark = svg('svg', { viewBox: '0 0 24 24', class: 'thread-objective-mark', fill: 'none', stroke: 'currentColor',
    'stroke-width': 1.6, 'stroke-linecap': 'round', 'stroke-linejoin': 'round' });
  mark.append(svg('circle', { cx: 12, cy: 12, r: 9 }), svg('circle', { cx: 12, cy: 12, r: 5 }),
    svg('circle', { cx: 12, cy: 12, r: 1.6, fill: 'currentColor', stroke: 'none' }));
  return mark;
}

module.exports = { objectiveMark };
