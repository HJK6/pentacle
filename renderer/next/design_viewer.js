'use strict';

const { getDesignTarget } = require('./design_board');
const { designThumbnailUrl, mountDesignCanvas, pointerIcon } = require('./design_canvas');
const { dashboardHome, drawDashboardTile, drawProjectChoices } = require('./dashboard_home');

const catalogInterval = 10_000;
const seenKey = 'pentacle.next.design.seen';
const fullIcon = '<svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true"><path d="M9 4H4v5m11-5h5v5m-5 11h5v-5M4 15v5h5"/></svg>';
const backIcon = '<svg viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true"><path d="m10 3-5 5 5 5"/></svg>';
const closeIcon = '<svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true"><path d="m6 6 12 12M18 6 6 18"/></svg>';
const searchIcon = '<svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" aria-hidden="true"><circle cx="10.5" cy="10.5" r="5.5"/><path d="m15 15 4.5 4.5"/></svg>';
const downIcon = '<svg viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true"><path d="m4.5 6.5 3.5 3.5 3.5-3.5"/></svg>';
const phoneScreen = screen => screen.w < screen.h;

function relativeTime(value, now) {
  const minutes = Math.max(0, Math.floor((now - Date.parse(value)) / 60_000));
  if (!Number.isFinite(minutes)) return '';
  if (minutes === 0) return 'just now';
  if (minutes < 60) return minutes + 'm ago';
  if (minutes < 1440) return Math.floor(minutes / 60) + 'h ago';
  return Math.floor(minutes / 1440) + 'd ago';
}

// Design's catalog in the shared dashboard Home: filter, recent row, project cards and search.
function designHome(projects) {
  return dashboardHome(projects.map(project => ({ ...project, items: project.designs ?? [] })), {
    updated: design => design.changed_at ?? '', id: design => design.id, title: design => design.title,
  });
}

function createDesignViewer(root, options = {}) {
  const document = root.ownerDocument;
  const window = document.defaultView;
  const fetch = options.fetch ?? window.fetch.bind(window);
  const phone = () => !!options.embedded || window.innerWidth < 600;
  let lifetime, request, timer, observer;
  let catalog, homeData, etag, failed, notice, requestedTarget, active, canvas;
  let projectFilter = null, query = '', searching = false, wide = false, seen = {};
  let pullStart = null, pulled = 0, popup = null, paintChoices = null;

  function add(parent, tag, className = '', text) {
    const element = document.createElement(tag);
    element.className = className;
    if (text !== undefined) element.textContent = text;
    parent.append(element);
    return element;
  }

  function control(parent, label, className, content, onClick, icon = false) {
    const element = add(parent, 'button', className);
    element.type = 'button';
    if (icon) element.innerHTML = content;
    else element.textContent = content;
    if (icon || label !== content) element.setAttribute('aria-label', label);
    element.title = label;
    element.addEventListener('click', onClick);
    return element;
  }

  const dom = { add, button: (parent, label, className, onClick) => control(parent, label, className, label, onClick) };
  root.classList.add('design-viewer');
  const bar = add(root, 'header', 'design-bar');
  const homeBar = add(bar, 'div', 'design-home-bar');
  const title = control(homeBar, 'Design', 'design-title', 'Design', () => setPopup(popup === 'menu' ? null : 'menu'));
  // One filter instead of a row of projects: it reads the same with five projects or fifty.
  const filter = control(homeBar, 'Filter by project', 'design-filter', '', () => setPopup(popup === 'pick' ? null : 'pick'));
  filter.removeAttribute('aria-label');
  filter.setAttribute('aria-haspopup', 'true');
  const filterName = add(filter, 'span');
  filter.insertAdjacentHTML('beforeend', downIcon);
  const search = add(homeBar, 'input', 'design-search');
  search.type = 'search';
  search.placeholder = 'Search';
  search.autocomplete = 'off';
  search.setAttribute('aria-label', 'Search designs');
  search.addEventListener('input', () => { query = search.value; renderHome(); });
  const searchOpen = control(homeBar, 'Search', 'design-icon design-search-toggle', searchIcon, () => {
    searching = true;
    setPopup(null);
    search.focus();
  }, true);
  const searchClose = control(homeBar, 'Close search', 'design-icon design-search-toggle', closeIcon, () => {
    clearSearch();
    renderBar();
    renderHome();
    searchOpen.focus();
  }, true);
  const menu = add(homeBar, 'div', 'design-menu');
  control(menu, 'Reload', '', 'Reload', () => { setPopup(null); void refresh(); });
  const pick = add(homeBar, 'div', 'design-pick');
  menu.hidden = pick.hidden = true;
  const boardBar = add(bar, 'div', 'design-board-bar');
  control(boardBar, 'Back', 'design-icon', backIcon, () => goHome(), true);
  const breadcrumb = control(boardBar, 'Project', 'design-project-crumb', '', () => {
    const project = active.project.id;
    goHome(project);
  });
  add(boardBar, 'span', 'design-crumb-divider', '/').setAttribute('aria-hidden', 'true');
  const boardTitle = add(boardBar, 'strong', 'design-board-title');
  const actions = options.embedded ? null : add(bar, 'div', 'design-card-actions');
  if (actions) {
    if (options.onFullScreen) control(actions, 'Full screen', 'design-icon design-full', fullIcon, options.onFullScreen, true);
    if (options.onClose) control(actions, 'Close', 'design-icon', closeIcon, options.onClose, true);
  }
  const home = add(root, 'div', 'design-home');
  const pull = add(home, 'div', 'design-pull');
  pull.setAttribute('aria-hidden', 'true');
  const homeContents = add(home, 'div', 'design-home-contents');
  const board = add(root, 'div', 'design-board');
  const drawing = add(board, 'div', 'design-drawing');
  const update = add(board, 'div', 'design-update design-pill');
  update.hidden = true;
  add(update, 'span', '', 'New version');
  control(update, 'Show new version', '', 'Show', showUpdate);

  function clearSearch() {
    searching = false;
    search.value = query = '';
  }

  function renderBar() {
    if (projectFilter && homeData && !homeData.content(projectFilter, '').project) projectFilter = null;
    const narrowSearch = !wide && (searching || query !== '');
    homeBar.classList.toggle('is-searching', narrowSearch);
    title.hidden = filter.hidden = narrowSearch;
    search.hidden = !wide && !narrowSearch;
    searchOpen.hidden = wide || narrowSearch;
    searchClose.hidden = !narrowSearch;
    if (actions) actions.hidden = narrowSearch && !active;
    filterName.textContent = homeData?.content(projectFilter, '').project?.title ?? 'All projects';
    filter.classList.toggle('is-set', !!projectFilter);
    title.setAttribute('aria-expanded', String(popup === 'menu'));
    filter.setAttribute('aria-expanded', String(popup === 'pick'));
    menu.hidden = popup !== 'menu';
    pick.hidden = popup !== 'pick';
  }

  function setPopup(kind) {
    popup = kind;
    pick.replaceChildren();
    paintChoices = null;
    if (kind === 'pick') {
      const find = homeData?.hasProjectFind ? add(pick, 'input', 'design-project-find') : null;
      const list = add(pick, 'div', 'design-pick-list');
      const paint = paintChoices = () => drawProjectChoices(dom, list,
        homeData?.projectChoices(find?.value ?? '', { includeAll: true }) ?? [], projectFilter, chooseProject);
      paint();
      if (find) {
        find.type = 'search';
        find.placeholder = 'Find a project';
        find.autocomplete = 'off';
        find.setAttribute('aria-label', find.placeholder);
        find.addEventListener('input', paint);
      }
      renderBar();
      if (find && !phone()) find.focus();
      return;
    }
    renderBar();
  }

  function chooseProject(id) {
    projectFilter = id;
    clearSearch();
    setPopup(null);
    renderHome();
    home.scrollTop = 0;
  }

  function readSeen() {
    try {
      const stored = JSON.parse(window.localStorage.getItem(seenKey));
      if (stored && typeof stored === 'object') return stored;
    } catch {}
    return {};
  }

  function markSeen(project, design) {
    seen[project.id + '/' + design.id] = design.changed_at;
    try { window.localStorage.setItem(seenKey, JSON.stringify(seen)); } catch {}
  }

  function changed(project, design) {
    return !!design.changed_at && seen[project.id + '/' + design.id] !== design.changed_at;
  }

  function viewsOf(project) {
    return new Map((project.manifest?.views ?? []).map(view => [view.id, view]));
  }

  function renderTile(parent, project, design, mixed = false) {
    const views = viewsOf(project);
    const tile = control(parent, design.title, 'design-tile', '', () => openDesign(project, design));
    const pictures = add(tile, 'div', 'design-tile-pictures');
    const screens = design.nodes.filter(node => node.type === 'screen');
    const first = screens[0];
    const selected = first && phoneScreen(first) ? screens.filter(phoneScreen).slice(0, 3) : screens.slice(0, 1);
    pictures.classList.toggle('is-phone', selected.length > 0 && phoneScreen(selected[0]));
    for (const screen of selected) {
      const url = designThumbnailUrl(project, views.get(screen.view));
      if (!url) continue;
      const image = add(pictures, 'img', 'design-tile-still');
      image.alt = '';
      image.src = url;
      image.loading = 'lazy';
      image.decoding = 'async';
    }
    if (screens.some(screen => views.get(screen.view)?.variant === 'prototype')) {
      const badge = add(pictures, 'span', 'design-tile-prototype');
      badge.setAttribute('aria-label', 'Prototype');
      badge.innerHTML = pointerIcon;
    }
    const name = add(tile, 'span', 'design-tile-name');
    if (changed(project, design)) add(name, 'span', 'design-unread').setAttribute('aria-label', 'New or changed');
    add(name, 'span', '', design.title);
    const changeAge = relativeTime(design.changed_at, Date.now());
    add(tile, 'span', 'design-tile-meta', (mixed ? project.title : screens.length + (screens.length === 1 ? ' screen' : ' screens')) +
      (changeAge ? ' · ' + changeAge : ''));
  }

  // A project's picture is the first screens of its newest designs: two, or three phone screens.
  function renderProject(parent, project) {
    const designs = project.entries.map(entry => entry.item);
    const views = viewsOf(project);
    const firsts = designs.map(design => design.nodes.find(node => node.type === 'screen')).filter(Boolean);
    const phoneShaped = !!firsts[0] && phoneScreen(firsts[0]);
    const pictures = firsts.slice(0, phoneShaped ? 3 : 2).map(screen => designThumbnailUrl(project, views.get(screen.view))).filter(Boolean);
    const changeAge = relativeTime(designs[0].changed_at, Date.now());
    const card = drawDashboardTile(dom, parent, {
      title: project.title, pictures,
      note: designs.length + (designs.length === 1 ? ' design' : ' designs') + (changeAge ? ' · ' + changeAge : ''),
      changed: designs.some(design => changed(project, design)),
      choose: () => chooseProject(project.id),
    });
    card.dataset.project = project.id;
    card.querySelector('.dash-home-pictures').classList.toggle('is-phone', phoneShaped);
  }

  // The recent row's style keeps one row; the tiles it wraps leave the tab order.
  function clipRecent() {
    const tiles = [...homeContents.querySelectorAll('.design-recent > .design-tile')];
    for (const tile of tiles) {
      const wrapped = tile.offsetTop > tiles[0].offsetTop;
      tile.tabIndex = wrapped ? -1 : 0;
      tile.toggleAttribute('aria-hidden', wrapped);
    }
  }

  function renderHome() {
    const scroll = home.scrollTop;
    homeContents.replaceChildren();
    if (notice) add(homeContents, 'p', 'design-notice', notice).setAttribute('role', 'status');
    if (!catalog) {
      const message = add(homeContents, 'div', 'design-empty');
      add(message, 'p', '', failed ? 'Design did not load' : 'Loading…').setAttribute('role', 'status');
      if (failed) control(message, 'Try again', '', 'Try again', () => { failed = false; renderHome(); void refresh(); });
      return;
    }
    const state = homeData.content(projectFilter, query);
    if (state.empty) add(homeContents, 'p', 'design-empty', 'No designs yet.');
    else if (!state.matches.length) add(homeContents, 'p', 'design-empty', 'Nothing matches “' + query.trim() + '”.');
    else if (state.project || state.searching) {
      const grid = add(homeContents, 'div', 'design-grid');
      for (const { project, item } of state.matches) renderTile(grid, project, item, !state.project);
    } else {
      add(homeContents, 'h2', 'design-project-title', 'Recent');
      const recent = add(homeContents, 'div', 'design-grid design-recent');
      for (const { project, item } of state.recent) renderTile(recent, project, item, true);
      add(homeContents, 'h2', 'design-project-title', 'Projects');
      const projects = add(homeContents, 'div', 'design-grid design-projects');
      for (const project of state.projects) renderProject(projects, project);
      clipRecent();
    }
    home.scrollTop = scroll;
  }

  function renderMode() {
    homeBar.hidden = home.hidden = !!active;
    boardBar.hidden = board.hidden = !active;
    renderBar();
    if (active) {
      breadcrumb.textContent = active.project.title;
      breadcrumb.setAttribute('aria-label', active.project.title);
      breadcrumb.title = active.project.title;
      boardTitle.textContent = active.design.title;
    }
  }

  function navigate(current) {
    const target = active ? { project_id: active.project.id, design_id: active.design.id } : null;
    if (target && current) target.view_id = current;
    options.onNavigate?.(target);
  }

  function openDesign(project, design, screen, previous = null, focus = true) {
    notice = '';
    requestedTarget = undefined;
    active = { project, design };
    markSeen(project, design);
    canvas?.destroy();
    setPopup(null);
    update.hidden = true;
    renderMode();
    canvas = mountDesignCanvas(drawing, {
      project, design, phone, fetch,
      screenId: screen?.view,
      camera: previous?.camera,
      overview: previous?.overview,
      onBack: () => goHome(),
      onScreenChange: navigate,
    });
    // A single-screen board opens with its screen current, but its board
    // address stays canonical until the reader selects that screen.
    navigate(screen?.view);
    if (focus) canvas.focus();
  }

  function goHome(project = projectFilter, missing = false) {
    if (active) {
      canvas?.destroy();
      canvas = null;
      home.scrollTop = 0;
    }
    active = null;
    requestedTarget = undefined;
    projectFilter = project;
    notice = missing ? 'This design is no longer available.' : '';
    renderMode();
    renderHome();
    navigate();
  }

  function pendingUpdate() {
    if (!active || !catalog) return null;
    const { project, design } = getDesignTarget(catalog.projects, {
      project_id: active.project.id, design_id: active.design.id,
    });
    if (!design) {
      const latest = catalog.projects.find(project => project.id === active.project.id);
      if (latest && !latest.revision_id) return null;
      return { missing: true };
    }
    return design.changed_at !== active.design.changed_at ? { project, design } : null;
  }

  function showUpdate() {
    const pending = pendingUpdate();
    if (!pending) return;
    if (pending.missing) { goHome(undefined, true); return; }
    const snapshot = canvas.snapshot();
    const screen = pending.design.nodes.find(node => node.type === 'screen' && node.view === snapshot.current);
    openDesign(pending.project, pending.design, screen, snapshot);
  }

  async function refresh() {
    if (!lifetime || request) return;
    const pending = new window.AbortController();
    request = pending;
    try {
      const response = await fetch('/api/designs', {
        headers: etag ? { 'If-None-Match': etag } : {}, signal: pending.signal,
      });
      if (pending.signal.aborted || response.status === 304) return;
      if (!response.ok) throw new Error('Design catalog unavailable');
      const next = await response.json();
      if (pending.signal.aborted) return;
      if (next?.schema !== 'design-catalog.v1' || !Array.isArray(next.projects)) {
        throw new Error('Invalid Design catalog');
      }
      catalog = next;
      homeData = designHome(next.projects);
      etag = response.headers.get('ETag');
      failed = false;
      if (requestedTarget) {
        const found = getDesignTarget(catalog.projects, requestedTarget);
        if (found.design) openDesign(found.project, found.design, found.screen);
        else goHome(undefined, true);
      } else if (active) {
        update.hidden = !pendingUpdate();
      } else {
        renderBar();
        paintChoices?.();
        renderHome();
      }
    } catch (error) {
      if (pending.signal.aborted || catalog) return;
      failed = true;
      renderHome();
    } finally {
      if (request === pending) request = null;
    }
  }

  function setPull(amount) {
    pulled = amount;
    pull.style.height = amount + 'px';
    pull.classList.toggle('ready', amount >= 56);
  }

  function size() {
    root.classList.toggle('design-phone', phone());
    wide = root.clientWidth >= 860;
    renderBar();
    if (!active) clipRecent();
    canvas?.resize();
  }

  function handleKey(event) {
    if (!lifetime || event.defaultPrevented || event.altKey || event.ctrlKey || event.metaKey) return false;
    // On Home, Escape closes what is open, then clears the filter and search; with
    // neither it stays unhandled so the page can leave full screen.
    if (!active && event.key === 'Escape') {
      if (popup) {
        const opener = popup === 'menu' ? title : filter;
        setPopup(null);
        opener.focus();
      } else if (projectFilter || searching || query) {
        projectFilter = null;
        clearSearch();
        renderBar();
        renderHome();
        home.scrollTop = 0;
      } else return false;
      return true;
    }
    if (event.target?.closest?.('input, textarea, select, [contenteditable="true"]')) return false;
    return canvas?.handleKey(event.key) ?? false;
  }

  function open(target = null) {
    close();
    lifetime = new window.AbortController();
    const signal = lifetime.signal;
    root.dataset.designView = options.embedded ? 'embed' : 'workspace';
    requestedTarget = target;
    seen = readSeen();
    clearSearch();
    renderMode();
    renderHome();
    size();
    if (window.ResizeObserver) {
      observer = new window.ResizeObserver(size);
      observer.observe(root);
    }
    window.addEventListener('resize', size, { signal });
    document.addEventListener('click', event => {
      if (popup && ![menu, pick, title, filter].some(node => node.contains(event.target))) setPopup(null);
    }, { signal });
    home.addEventListener('touchstart', event => {
      pullStart = phone() && home.scrollTop <= 0 && event.touches.length === 1 ? event.touches[0].clientY : null;
    }, { signal, passive: true });
    home.addEventListener('touchmove', event => {
      if (pullStart === null || event.touches.length !== 1) return;
      const distance = event.touches[0].clientY - pullStart;
      if (distance <= 0) { setPull(0); return; }
      if (event.cancelable) event.preventDefault();
      setPull(Math.min(76, distance / 2));
    }, { signal, passive: false });
    home.addEventListener('touchend', () => {
      pullStart = null;
      const ready = pulled >= 56;
      setPull(0);
      if (ready) void refresh();
    }, { signal });
    home.addEventListener('touchcancel', () => { pullStart = null; setPull(0); }, { signal });
    timer = window.setInterval(refresh, catalogInterval);
    if (!target) navigate();
    return refresh();
  }

  function close() {
    lifetime?.abort();
    lifetime = null;
    request?.abort();
    request = null;
    window.clearInterval(timer);
    observer?.disconnect();
    observer = null;
    canvas?.destroy();
    canvas = null;
    active = catalog = homeData = etag = requestedTarget = null;
    failed = false;
    notice = '';
    clearSearch();
    projectFilter = pullStart = null;
    home.scrollTop = 0;
    setPopup(null);
    setPull(0);
  }

  return { open, close, refresh, handleKey };
}

module.exports = { createDesignViewer, relativeTime };
