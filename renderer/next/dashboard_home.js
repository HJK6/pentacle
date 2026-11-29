'use strict';

// A dashboard supplies groups of items and the fields its catalog uses for
// ordering and display. Home and the model/board switcher share those groups.
function dashboardHome(projects, { updated, id, title }) {
  const byDate = (a, b) => updated(b.item).localeCompare(updated(a.item)) ||
    a.project.id.localeCompare(b.project.id) || id(a.item).localeCompare(id(b.item));
  const groups = projects.filter(project => project.items.length).map(project => ({
    ...project,
    entries: project.items.map(item => ({ project, item })).sort(byDate),
  }));
  const alphabetical = [...groups].sort((a, b) => a.title.localeCompare(b.title) || a.id.localeCompare(b.id));
  const newest = [...groups].sort((a, b) => byDate(a.entries[0], b.entries[0]));
  const all = groups.flatMap(project => project.entries).sort(byDate);
  const normalized = value => value.trim().toLowerCase();

  function content(filter, query) {
    const project = groups.find(group => group.id === filter);
    const q = normalized(query);
    const candidates = project?.entries ?? all;
    const matches = q ? candidates.filter(({ project, item }) => normalized(title(item) + ' ' + project.title).includes(q)) : candidates;
    return { project, matches, recent: all.slice(0, 8), projects: newest, empty: !all.length, searching: !!q };
  }

  function projectChoices(query, { includeAll = false } = {}) {
    const q = normalized(query);
    const rows = alphabetical.filter(project => normalized(project.title).includes(q))
      .map(project => ({ id: project.id, title: project.title, count: project.entries.length }));
    if (includeAll && !q) rows.unshift({ id: null, title: 'All projects', count: all.length });
    return rows;
  }

  return { content, projectChoices, hasProjectFind: groups.length > 8 };
}

function drawDashboardTile(dom, parent, { title, note, pictures, changed, choose }) {
  const tile = dom.button(parent, title, 'dash-home-tile', choose);
  tile.replaceChildren();
  const well = dom.add(tile, 'span', 'dash-home-pictures');
  well.dataset.count = pictures.length;
  for (const url of pictures) {
    const img = dom.add(well, 'img');
    img.alt = '';
    img.loading = 'lazy';
    img.src = url;
  }
  const heading = dom.add(tile, 'b', 'dash-home-title', title);
  if (changed) {
    const dot = dom.add(heading, 'i', 'dash-home-changed');
    dot.setAttribute('aria-label', 'Changed');
    heading.prepend(dot);
  }
  dom.add(tile, 'small', '', note);
  return tile;
}

function drawProjectChoices(dom, parent, rows, active, choose) {
  parent.replaceChildren();
  for (const row of rows) {
    const button = dom.button(parent, row.title, 'dash-project-choice', () => choose(row.id));
    button.setAttribute('aria-pressed', String(row.id === active));
    dom.add(button, 'small', '', row.count);
  }
}

module.exports = { dashboardHome, drawDashboardTile, drawProjectChoices };
