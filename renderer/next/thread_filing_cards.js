'use strict';
const { placeThreadFilings, threadFilingTarget } = require('../../pentacle-chat-core/src/services/threadFilings.ts');
const { threadFilingLabel } = require('../../pentacle-chat-core/src/services/threadFactLabels.ts');

function filingRow(doc, item) {
  const node = (tag, cls, text) => {
    const element = doc.createElement(tag); element.className = cls;
    if (text != null) element.textContent = text;
    return element;
  };
  const target = threadFilingTarget(item);
  const row = node(target ? 'button' : 'div', 'thread-filing-row');
  const name = node('span', 'thread-filing-name');
  name.append(node('b', '', item.name));
  row.append(node('small', '', threadFilingLabel(item)), name);
  if (!target) return row;
  row.type = 'button';
  const arrow = node('span', 'thread-filing-arrow', '›');
  arrow.setAttribute('aria-hidden', 'true');
  name.append(arrow);
  // The shell owns the lane views, so the line only says what was tapped.
  row.addEventListener('click', () => row.dispatchEvent(new doc.defaultView.CustomEvent('thread-filing-open', { bubbles: true, detail: target })));
  return row;
}
function filingCard(doc, card) {
  const element = doc.createElement('div'); element.className = 'thread-filing-card';
  const mark = doc.createElement('span'); mark.className = 'thread-filing-mark'; mark.setAttribute('aria-hidden', 'true');
  const rows = doc.createElement('div'); rows.className = 'thread-filing-rows';
  rows.append(...card.items.map(item => filingRow(doc, item)));
  element.append(mark, rows);
  return element;
}

const painted = new WeakMap();
// `rows` are the loaded messages in the order shown, each with its time and its row in the transcript.
function paintFilingCards(host, cards, rows, exhausted) {
  const old = new Map([...host.querySelectorAll?.('.thread-filing-card') || []].map(element => [element.dataset.card, element]));
  const placed = placeThreadFilings(cards, rows.map(item => item.at), exhausted);
  // Messages in one collapsed group share a row, so their cards are placed together, oldest first. Null is the top.
  const byRow = new Map();
  for (const [index, group] of [...placed].sort(([a], [b]) => a - b)) {
    const row = index < 0 ? null : rows[index].row;
    byRow.set(row, [...byRow.get(row) || [], ...group]);
  }
  for (const [row, group] of byRow) {
    let previous = row;
    // A card follows the fact lines of its message.
    while (previous?.nextSibling?.classList?.contains('thread-event-line')) previous = previous.nextSibling;
    const first = row ? null : rows[0].row;
    for (const card of group) {
      const key = JSON.stringify([card.saved_at, card.order]), content = JSON.stringify(card.items);
      let element = old.get(key);
      old.delete(key);
      if (!element || painted.get(element) !== content) {
        element?.remove();
        element = filingCard(host.ownerDocument, card);
        element.dataset.card = key;
        painted.set(element, content);
      }
      if (first) {
        if (element.nextSibling !== first) first.before(element);
      } else {
        if (previous.nextSibling !== element) previous.after(element);
        previous = element;
      }
    }
  }
  for (const element of old.values()) element.remove();
}
module.exports = { paintFilingCards };
