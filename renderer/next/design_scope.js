'use strict';

// What of a board Design mounts: the whole board, a set of its screens (a design review), or one
// section of a large board on the phone layout. Each is a board of its own for the canvas.

// A board with more screens than this opens as its sections on the phone layout.
const LARGE_BOARD = 24;
const phoneScreen = screen => screen.w < screen.h;

function boardScreens(design) {
  return design.nodes.filter(node => node.type === 'screen');
}

function boardSections(design) {
  return design.nodes.filter(node => node.type === 'section');
}

// A screen belongs to the first section its centre falls in, as the screen list groups them.
function sectionOf(sections, screen) {
  const x = screen.x + screen.w / 2, y = screen.y + screen.h / 2;
  return sections.find(section => x > section.x && x < section.x + section.w && y > section.y && y < section.y + section.h) ?? null;
}

// The ids that are screens of the board, in the set's order, set out in rows: four web screens or six
// phone screens a row, decided by the first; on the phone layout web screens stack and phone screens go
// two to a row. Only those screens are mounted: no section, arrow or note. Null when none is left.
function setDesign(design, ids, phoneLayout) {
  const byView = new Map(boardScreens(design).map(screen => [screen.view, screen]));
  const kept = ids.map(id => byView.get(id)).filter(Boolean);
  if (!kept.length) return null;
  const tall = phoneScreen(kept[0]);
  const columns = phoneLayout ? (tall ? 2 : 1) : tall ? 6 : 4;
  let x = 0, y = 0, rowHeight = 0;
  const nodes = kept.map((screen, index) => {
    if (index && index % columns === 0) { x = 0; y += rowHeight + 320; rowHeight = 0; }
    const node = { ...screen, x, y };
    x += screen.w + (phoneScreen(screen) ? 260 : 160);
    rowHeight = Math.max(rowHeight, screen.h);
    return node;
  });
  return { ...design, nodes };
}

function isSectioned(design, phoneLayout) {
  return phoneLayout && boardScreens(design).length > LARGE_BOARD && boardSections(design).length > 1;
}

// Each section in board order with its screens. Screens in no section have no group.
function sectionGroups(design) {
  const sections = boardSections(design);
  const groups = new Map(sections.map(section => [section, []]));
  for (const screen of boardScreens(design)) groups.get(sectionOf(sections, screen))?.push(screen);
  return sections.map(section => ({ section, screens: groups.get(section) }));
}

// The first section of that title in board order.
function sectionByTitle(design, title) {
  return boardSections(design).find(section => section.title === title) ?? null;
}

// One section: its frame, its screens and the arrows whose two ends are both screens of it. Notes are left out.
function sectionDesign(design, section) {
  const sections = boardSections(design);
  const inside = new Set(boardScreens(design).filter(screen => sectionOf(sections, screen) === section).map(screen => screen.view));
  const nodes = design.nodes.filter(node => node === section || node.type === 'screen' && inside.has(node.view) ||
    node.type === 'arrow' && inside.has(node.from) && inside.has(node.to));
  return { ...design, nodes };
}

// The one open review of this board whose screens' view ids, in the card's order, are exactly the set;
// with none, or more than one, no review is known.
function reviewOf(open, target) {
  const ids = target.view_ids ?? [];
  const matches = open.filter(review => review.project_id === target.project_id && review.design_id === target.design_id &&
    (target.revision_id === undefined || review.revision_id === target.revision_id) &&
    review.screens.length === ids.length && review.screens.every((screen, index) => screen.view_id === ids[index]));
  return matches.length === 1 ? matches[0] : null;
}

module.exports = { LARGE_BOARD, boardScreens, isSectioned, reviewOf, sectionByTitle, sectionDesign, sectionGroups, sectionOf, setDesign };
