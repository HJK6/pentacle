'use strict';

const { PHONE_WIDTH } = require('./layout');
const { drawProjectChoices, drawDashboardTile } = require('./dashboard_home');
const { forgeHome, resolveForgeTarget, age } = require('./forge_catalog');
const { createForgeModel } = require('./forge_model');

const SEEN = 'pentacle.next.forge.seen';
const EMPTY = { projects: [] };
const SEARCH_WIDTH = 860;
const REFRESH_INTERVAL = 10_000;
const ICONS = {
  search: '<circle cx="10" cy="10" r="5"/><path d="m14 14 5 5"/>',
  close: '<path d="m6 6 12 12M18 6 6 18"/>',
  full: '<path d="M9 4H4v5m11-5h5v5m-5 11h5v-5M4 15v5h5"/>',
  back: '<path d="m14 5-7 7 7 7"/>',
  next: '<path d="m10 5 7 7-7 7"/>',
  details: '<rect x="4" y="5" width="16" height="14" rx="2"/><path d="M14 5v14"/>',
  fit: '<path d="M9 4H4v5m11-5h5v5m-5 11h5v-5M4 15v5h5"/><circle cx="12" cy="12" r="2"/>',
  explode: '<path d="m10 10-5-5m0 4V5h4m5 9 5 5m0-4v4h-4m-1-9 5-5m-4 0h4v4m-9 5-5 5m4 0H5v-4"/>',
  eye: '<path d="M2 12s4-6 10-6 10 6 10 6-4 6-10 6-10-6-10-6Z"/><circle cx="12" cy="12" r="2.5"/>',
  solo: '<rect x="7" y="7" width="10" height="10" rx="1"/><path d="M4 9V4h5m6 0h5v5m0 6v5h-5m-6 0H4v-5"/>',
  eyeOff: '<path d="M3 3l18 18m-4-4a12 12 0 0 1-5 1c-6 0-10-6-10-6a17 17 0 0 1 5-5m4-1h1c6 0 10 6 10 6l-2 2"/>',
  down: '<path d="m7 10 5 5 5-5"/>',
  more: '<circle cx="5" cy="12" r="1"/><circle cx="12" cy="12" r="1"/><circle cx="19" cy="12" r="1"/>',
};

function createForgeViewer(root, options = {}) {
  const { embedded = false, onNavigate, onFullScreen, onClose } = options;
  const document = root.ownerDocument;
  const window = document.defaultView;
  const fetch = options.fetch ?? window.fetch.bind(window);
  let open = false, pending, catalog, homeData, wanted, active, notice, failed;
  let etag, timer, pullStart;
  let projectFilter = null, query = '', searching = false, pop = null, seen = null;
  let phone = false, wide = false, recentLimit = 1, headset = false;
  const xr = window.navigator.xr;

  function add(parent, tag, className = '', text) {
    const element = document.createElement(tag);
    element.className = className;
    if (text !== undefined) element.textContent = text;
    parent.append(element);
    return element;
  }

  function button(parent, label, className, click, icon) {
    const element = add(parent, 'button', className);
    element.type = 'button';
    if (icon) {
      element.innerHTML = '<svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' + ICONS[icon] + '</svg>';
      element.setAttribute('aria-label', label);
      element.title = label;
    } else element.textContent = label;
    element.addEventListener('click', click);
    return element;
  }

  const dom = { add, button };
  const bar = add(root, 'header', 'forge-bar');
  if (!embedded) bar.dataset.grab = 'dash';
  const homeBar = add(bar, 'div', 'forge-home-bar');
  const title = button(homeBar, 'Forge', 'forge-title', () => togglePopup('menu'));
  const filter = button(homeBar, 'All projects', 'forge-filter', () => togglePopup('projects'));
  const filterName = add(filter, 'span');
  filter.firstChild.remove();
  add(filter, 'span', 'forge-chevron', '⌄').ariaHidden = 'true';
  const modelBar = add(bar, 'div', 'forge-model-bar');
  const back = button(modelBar, 'Back', 'icon-button', () => showHome(), 'back');
  const projectCrumb = button(modelBar, '', 'forge-project-crumb', () => chooseProject(active.project.id));
  add(modelBar, 'span', 'forge-divider', '/').ariaHidden = 'true';
  const modelName = button(modelBar, '', 'forge-model-name', () => togglePopup('switch'));
  const modelMore = button(modelBar, 'Menu', 'icon-button', () => togglePopup('menu'), 'more');
  const detailsButton = button(modelBar, 'Details', 'icon-button forge-details-toggle', changeDetails, 'details');
  const searchArea = add(bar, 'div', 'forge-search-area');
  const search = add(searchArea, 'input', 'forge-search');
  search.type = 'search';
  search.placeholder = 'Search';
  search.autocomplete = 'off';
  search.setAttribute('aria-label', 'Search models');
  search.addEventListener('input', () => { query = search.value; renderHome(); });
  const searchButton = button(searchArea, 'Search', 'icon-button', () => {
    searching = true;
    closePopup();
    renderBar();
    search.focus();
  }, 'search');
  const searchClose = button(searchArea, 'Close search', 'icon-button', () => {
    clearSearch();
    renderBar();
    renderHome();
    searchButton.focus();
  }, 'close');
  const actions = add(bar, 'div', 'forge-actions');
  const full = embedded ? null : button(actions, 'Full screen', 'icon-button fullscreen forge-full', onFullScreen, 'full');
  if (!embedded) button(actions, 'Close', 'icon-button forge-close', onClose, 'close');
  const popup = add(root, 'div', 'forge-popup');
  popup.hidden = true;
  const home = add(root, 'div', 'forge-home');
  const model = add(root, 'div', 'forge-model');
  const version = add(model, 'div', 'forge-version forge-pill');
  add(version, 'span', '', 'New version');
  button(version, 'Show', 'forge-version-show', showVersion);
  version.hidden = true;
  const scene = createForgeModel(model, dom, {
    onStep: showView, onPick: closePopup, onOpenViews: closePopup, fetch, load: options.loadViewer,
  });

  function changeDetails() {
    if (!scene.toggleDetails()) return false;
    detailsButton.setAttribute('aria-pressed', String(scene.detailsOpen));
    return true;
  }

  function clearSearch() {
    searching = false;
    search.value = query = '';
  }

  function modelKey(project, item) { return project.id + '/' + item.sheet.id; }

  function changed(project, item) {
    return item.published_at !== seen[modelKey(project, item)];
  }

  function saveSeen() {
    try { window.localStorage.setItem(SEEN, JSON.stringify(seen)); } catch {}
  }

  function markOpened({ project, model }) {
    seen[modelKey(project, model)] = model.published_at;
    saveSeen();
  }

  function renderBar() {
    const narrowSearch = !active && searching && !wide;
    homeBar.hidden = !!active || narrowSearch;
    modelBar.hidden = !active;
    searchArea.hidden = !!active;
    search.hidden = !wide && !searching;
    searchButton.hidden = wide || searching;
    searchClose.hidden = !narrowSearch;
    actions.hidden = narrowSearch;
    if (full) full.hidden = phone;
    title.setAttribute('aria-expanded', String(!active && pop === 'menu'));
    filter.setAttribute('aria-expanded', String(pop === 'projects'));
    filterName.textContent = homeData.content(projectFilter, '').project?.title ?? 'All projects';
    if (!active) return;
    detailsButton.hidden = phone;
    detailsButton.setAttribute('aria-pressed', String(scene.detailsOpen));
    projectCrumb.textContent = active.project.title;
    modelName.textContent = active.model.sheet.title + ' ⌄';
    modelName.setAttribute('aria-expanded', String(pop === 'switch'));
    modelMore.setAttribute('aria-expanded', String(pop === 'menu'));
  }

  function renderMode() {
    home.hidden = !!active;
    model.hidden = !active;
    renderBar();
    renderVersion();
  }

  function modelTile(parent, { project, item }, mixed) {
    const note = age(item.sheet.updated, Date.now());
    const tile = drawDashboardTile(dom, parent, {
      title: item.sheet.title, note: mixed ? project.title + ' · ' + note : note,
      pictures: [item.views[0].picture_url], changed: changed(project, item),
      choose: () => showModel({ project_id: project.id, model_id: item.sheet.id }),
    });
    tile.dataset.model = item.sheet.id;
  }

  function renderHome({ reset = false } = {}) {
    const scroll = reset ? 0 : home.scrollTop;
    home.replaceChildren();
    if (notice) add(home, 'p', 'forge-notice', notice);
    if (failed) {
      add(home, 'p', 'forge-notice', 'Forge did not load');
      button(home, 'Try again', 'forge-retry', refresh);
    } else if (catalog) {
      const state = homeData.content(projectFilter, query);
      const grid = (className = '') => add(home, 'div', 'dash-home-grid ' + className);
      if (state.empty) add(home, 'p', 'forge-notice', 'No models yet.');
      else if (!state.matches.length) add(home, 'p', 'forge-notice', 'Nothing matches.');
      else if (state.project || state.searching) {
        const list = grid();
        state.matches.forEach(entry => modelTile(list, entry, !state.project));
      } else {
        add(home, 'h2', 'dash-home-heading', 'Recent');
        const recent = grid('dash-home-recent');
        state.recent.slice(0, recentLimit).forEach(entry => modelTile(recent, entry, true));
        add(home, 'h2', 'dash-home-heading', 'Projects');
        const projects = grid();
        for (const project of state.projects) {
          const items = project.entries.map(entry => entry.item);
          const count = items.length;
          const tile = drawDashboardTile(dom, projects, {
            title: project.title, note: count + (count === 1 ? ' model · ' : ' models · ') + age(items[0].sheet.updated, Date.now()),
            pictures: items.slice(0, 3).map(item => item.views[0].picture_url),
            changed: items.some(item => changed(project, item)), choose: () => chooseProject(project.id),
          });
          tile.dataset.project = project.id;
        }
      }
    }
    home.scrollTop = scroll;
  }

  function getUpdate() {
    if (!active || !catalog) return null;
    const { project, model, index } = active;
    const next = resolveForgeTarget(catalog, {
      project_id: project.id, model_id: model.sheet.id, view_id: model.views[index].id,
    });
    if (!next) return { missing: true };
    return next.model.revision !== model.revision ? next : null;
  }

  function renderVersion() { version.hidden = !getUpdate(); }

  function showVersion() {
    const next = getUpdate();
    if (!next) return;
    if (next.missing) { showHome(true); return; }
    const same = next.model.views[next.index].id === active.model.views[active.index].id;
    const camera = same ? scene.snapshot() : undefined;
    active = { ...next, explicitView: active.explicitView || next.index !== 0 };
    markOpened(active);
    closePopup();
    renderMode();
    scene.show(active, camera);
    navigateModel();
  }

  function closePopup() {
    pop = null;
    popup.hidden = true;
    renderBar();
  }

  function togglePopup(kind) {
    if (pop === kind) { closePopup(); return; }
    pop = kind;
    scene.setViewsOpen(false);
    popup.hidden = false;
    popup.dataset.kind = kind;
    popup.replaceChildren();
    renderBar();
    if (kind === 'menu') {
      drawMenu();
      return;
    }
    if (kind === 'controls') {
      const list = add(popup, 'dl', 'forge-controls');
      for (const [action, shortcut] of [
        ['Turn', 'Drag'], ['Slide', 'Right-drag'], ['Zoom', 'Scroll'], ['Pick a part', 'Click'],
        ['Show everything', 'F'], ['Pull apart', 'E'], ['Hide the part', 'H'], ['Change view', '← →'], ['Details', 'I'],
      ]) {
        add(list, 'dt', '', action);
        add(list, 'dd', '', shortcut);
      }
      return;
    }

    const switcher = kind === 'switch';
    let selected = switcher ? active.project.id : projectFilter;
    const columns = add(popup, 'div', switcher ? 'forge-switch-columns' : 'forge-filter-list');
    const left = add(columns, 'div', 'forge-projects');
    const find = homeData.hasProjectFind ? add(left, 'input', 'forge-search forge-project-find') : null;
    if (find) {
      find.placeholder = 'Find a project';
      find.setAttribute('aria-label', find.placeholder);
    }
    const list = add(left, 'div', 'forge-project-options');
    const items = switcher ? add(columns, 'div', 'forge-switch-models') : null;
    function paintLeft() {
      drawProjectChoices(dom, list, homeData.projectChoices(find?.value ?? '', { includeAll: !switcher }), selected, id => {
        if (!switcher) { chooseProject(id); return; }
        selected = id;
        paintLeft();
        paintRight();
      });
    }
    function paintRight() {
      if (!items) return;
      items.replaceChildren();
      const project = homeData.content(selected, '').project;
      for (const entry of project?.entries ?? []) modelTile(items, entry, false);
    }
    paintLeft();
    paintRight();
    if (find) {
      find.addEventListener('input', paintLeft);
      if (!phone) find.focus();
    }
  }

  function drawMenu() {
    popup.replaceChildren();
    if (active && !phone) button(popup, 'Controls', 'forge-menu-row', () => togglePopup('controls'));
    button(popup, 'Reload', 'forge-menu-row', () => { closePopup(); void refresh(); });
    if (active && headset) button(popup, 'View in headset', 'forge-menu-row', () => {
      closePopup();
      void scene.enterHeadset(xr)?.catch(() => {});
    });
  }

  async function checkHeadset() {
    try {
      headset = !!(await xr?.isSessionSupported?.('immersive-vr'));
    } catch { headset = false; }
    if (open && pop === 'menu') drawMenu();
  }

  function chooseProject(id) {
    projectFilter = id;
    showHome();
  }

  function showHome(missing = false) {
    if (active) scene.clear();
    active = null;
    clearSearch();
    closePopup();
    notice = missing ? 'This model is no longer available.' : '';
    renderMode();
    renderHome({ reset: true });
    onNavigate?.(null);
  }

  function showModel(target) {
    const resolved = resolveForgeTarget(catalog, target);
    if (!resolved) { showHome(true); return; }
    active = resolved;
    markOpened(active);
    notice = '';
    clearSearch();
    closePopup();
    renderMode();
    scene.show(active);
    navigateModel();
    back.focus();
  }

  function showView(index) {
    active = { ...active, index, explicitView: true };
    closePopup();
    scene.show(active);
    navigateModel();
  }

  function navigateModel() {
    const { project, model: item, index, explicitView } = active;
    onNavigate?.({
      project_id: project.id, model_id: item.sheet.id,
      ...(explicitView ? { view_id: item.views[index].id } : {}),
    });
  }

  function measure() {
    const nextPhone = embedded || window.innerWidth < PHONE_WIDTH;
    const nextWide = !nextPhone && root.clientWidth >= SEARCH_WIDTH;
    const homeWidth = home.clientWidth || root.clientWidth;
    const columns = nextPhone ? 2 : Math.max(1, Math.floor((homeWidth - 14) / 228));
    if (phone !== nextPhone || wide !== nextWide) {
      phone = nextPhone;
      wide = nextWide;
      root.classList.toggle('forge-phone', phone);
      scene.setPhone(phone);
      if (phone && pop === 'controls') closePopup();
      if (pop === 'menu') drawMenu();
      renderBar();
    }
    if (recentLimit !== columns) {
      recentLimit = columns;
      if (!active) renderHome();
    }
  }

  function outside(event) {
    const path = event.composedPath();
    if (scene.viewsOpen && !path.some(node => node.classList?.contains('forge-view-name') || node.classList?.contains('forge-view-list'))) scene.setViewsOpen(false);
    if (pop && ![popup, title, filter, modelName, modelMore].some(node => path.includes(node))) closePopup();
  }

  async function refresh() {
    if (!open || pending) return;
    const request = new window.AbortController();
    pending = request;
    try {
      const response = await fetch('/api/models', {
        signal: request.signal, headers: etag ? { 'If-None-Match': etag } : {},
      });
      if (request.signal.aborted || response.status === 304) return;
      if (!response.ok) throw new Error('Forge catalog unavailable');
      const next = await response.json();
      if (request.signal.aborted) return;
      if (next?.schema !== 'model-catalog.v1' || !Array.isArray(next.projects)) throw new Error('Invalid Forge catalog');
      homeData = forgeHome(next);
      if (seen === null) {
        seen = Object.fromEntries(next.projects.flatMap(project =>
          project.models.map(model => [modelKey(project, model), model.published_at])));
        saveSeen();
      }
      catalog = next;
      etag = response.headers?.get('ETag');
      projectFilter = homeData.content(projectFilter, '').project?.id ?? null;
      failed = false;
      if (wanted) {
        const target = wanted;
        wanted = null;
        showModel(target);
      } else if (!active) {
        renderBar();
        renderHome();
      } else renderVersion();
    } catch {
      if (request.signal.aborted || catalog) return;
      failed = true;
      renderHome();
    } finally {
      if (pending === request) pending = null;
    }
  }

  home.addEventListener('touchstart', event => {
    pullStart = phone && !home.scrollTop && event.touches.length === 1 ? event.touches[0].clientY : null;
  }, { passive: true });
  home.addEventListener('touchmove', event => {
    if (event.touches.length !== 1 || home.scrollTop > 0) pullStart = null;
  }, { passive: true });
  home.addEventListener('touchcancel', () => { pullStart = null; });
  home.addEventListener('touchend', event => {
    if (pullStart !== null && pullStart !== undefined && event.changedTouches[0].clientY - pullStart >= 60) void refresh();
    pullStart = null;
  }, { passive: true });

  homeData = forgeHome(EMPTY);
  const observer = new window.ResizeObserver(measure);
  return {
    open(target) {
      if (!open) {
        seen = null;
        try {
          const saved = JSON.parse(window.localStorage.getItem(SEEN));
          if (saved && typeof saved === 'object' && !Array.isArray(saved)) seen = saved;
        } catch {}
      }
      wanted = target;
      open = true;
      window.clearInterval(timer);
      timer = window.setInterval(() => { void refresh(); }, REFRESH_INTERVAL);
      observer.observe(root);
      observer.observe(home);
      document.addEventListener('click', outside);
      measure();
      renderMode();
      renderHome();
      onNavigate?.(target);
      void checkHeadset();
      return refresh();
    },
    close() {
      open = false;
      window.clearInterval(timer);
      pullStart = null;
      etag = null;
      scene.clear();
      pending?.abort();
      pending = catalog = wanted = active = null;
      homeData = forgeHome(EMPTY);
      projectFilter = null;
      failed = false;
      notice = '';
      clearSearch();
      closePopup();
      observer.disconnect();
      document.removeEventListener('click', outside);
    },
    handleKey(event) {
      if (event.key === 'Escape') {
        if (pop) closePopup();
        else if (scene.viewsOpen) scene.setViewsOpen(false);
        else if (active && scene.clearPick()) { /* leave the model open */ }
        else if (active) showHome();
        else if (projectFilter) chooseProject(null);
        else if (searching || query) { clearSearch(); renderBar(); renderHome(); }
        else return false;
        return true;
      }
      if (!active || event.metaKey || event.ctrlKey || event.altKey ||
          event.target?.closest?.('input, textarea, select, [contenteditable=true]')) return false;
      switch (event.key.toLowerCase()) {
        case 'f': return scene.showEverything();
        case 'e': return scene.toggleExplode();
        case 'i': return changeDetails();
        case 'h': return scene.hidePicked();
        case '?':
          if (phone) return false;
          togglePopup('controls');
          return true;
        case 'arrowleft': return scene.step(-1);
        case 'arrowright': return scene.step(1);
        default: return false;
      }
    },
    setFullScreen(active) {
      if (!full) return;
      full.title = active ? 'Leave full screen' : 'Full screen';
      full.setAttribute('aria-label', full.title);
      full.setAttribute('aria-pressed', String(active));
    },
  };
}

module.exports = { createForgeViewer };
