'use strict';

// What the phone draws for a lane that has no stored icon: the icon of the first row whose keywords its name contains,
// otherwise its monogram (two initials). The rows are the phone's ordered keyword lists, kept here for the web card
// alone; the web's own `lane_icons.json`, which other code reads, is not changed by it.
const PHONE_KEYWORDS = Object.freeze([
  ['phone', ['mobile', 'phone', 'ios', 'android']],
  ['flask', ['test', 'experiment', 'harness']],
  ['bug', ['defect', 'bug', 'repair', 'closure']],
  ['cube', ['3d', 'print', 'filament']],
  ['bot', ['automation', 'bot', 'agent']],
  ['truck', ['dispo', 'delivery', 'shipping']],
  ['columns', ['government', 'contract']],
  ['rocket', ['deploy', 'release', 'launch']],
  ['hammer', ['build', 'polish', 'construction']],
  ['eye', ['observer', 'monitor', 'scry']],
  ['camera', ['camera', 'image', 'photo']],
  ['cursor', ['cursor', 'editor']],
  ['home', ['house', 'home', 'household']],
  ['book', ['docs', 'documentation', 'memory', 'book']],
  ['chart', ['trading', 'market', 'analytics', 'chart']],
  ['shield', ['security', 'audit', 'guard']],
  ['key', ['credential', 'auth', 'key']],
  ['leaf', ['garden', 'plant', 'leaf']],
  ['wrench', ['tool', 'fleet', 'infrastructure']],
  ['pentacle', ['pentacle']],
]);

function keywordIcon(title) {
  const text = String(title || '').toLocaleLowerCase('en-US');
  const row = PHONE_KEYWORDS.find(([, words]) => words.some(word => text.includes(word)));
  return row ? row[0] : null;
}

function monogram(title) {
  const words = String(title || '').trim().split(/\s+/).filter(Boolean);
  const text = words.length > 1 ? words.slice(0, 2).map(word => Array.from(word)[0]).join('') : Array.from(words[0] || '?').slice(0, 2).join('');
  return text.toLocaleUpperCase('en-US');
}

/** `known` holds the keys the card can draw; a stored icon is kept whenever it is one of them. */
function resolveLaneIcon(lane, known) {
  const stored = lane && lane.icon;
  const key = known.has(stored) ? stored : keywordIcon(lane && lane.title);
  return { key: key && known.has(key) ? key : null, monogram: monogram(lane && lane.title) };
}

module.exports = { keywordIcon, monogram, resolveLaneIcon };
