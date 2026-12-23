'use strict';

const { getDesignTarget } = require('./design_board');
const { designThumbnailUrl, mountDesignCanvas, pointerIcon } = require('./design_canvas');
const { boardScreens, isSectioned, reviewOf, sectionByTitle, sectionDesign, sectionGroups, setDesign } = require('./design_scope');
const { dashboardHome, drawDashboardTile, drawProjectChoices } = require('./dashboard_home');

const catalogInterval = 10_000;
const seenKey = 'pentacle.next.design.seen';
const fullIcon = '<svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true"><path d="M9 4H4v5m11-5h5v5m-5 11h5v-5M4 15v5h5"/></svg>';
const backIcon = '<svg viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true"><path d="m10 3-5 5 5 5"/></svg>';
const closeIcon = '<svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true"><path d="m6 6 12 12M18 6 6 18"/></svg>';
const searchIcon = '<svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" aria-hidden="true"><circle cx="10.5" cy="10.5" r="5.5"/><path d="m15 15 4.5 4.5"/></svg>';
const downIcon = '<svg viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true"><path d="m4.5 6.5 3.5 3.5 3.5-3.5"/></svg>';
const nextIcon = '<svg viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true"><path d="m6 3 5 5-5 5"/></svg>';
const phoneScreen = screen => screen.w < screen.h;
const count = (n, one) => n + ' ' + (n === 1 ? one : one + 's');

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
  // Open design reviews and their answer bar come from the Questions card; the Design-only page has neither.
  const reviews = options.embedded ? null : options.reviews ?? null;
  let lifetime, request, timer, observer, unsubscribeReviews;
  let catalog, homeData, etag, failed, notice, requestedTarget, active, canvas, answerBar, answerSet, reviewRow = '';
  let pinnedTarget = null, pinnedFailure = '';
  // The review that owns what Design shows: { id, origin: card | tile | address, project_id, design_id, ids }.
  // Only an explicit open makes one (the Questions card, a tile on Home, or an address whose set is exactly one
  // open review); it lasts while Design shows that board, its set or no set, and goes Home, to another board or
  // to another set without it.
  let owner = null;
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
  control(boardBar, 'Back', 'design-icon', backIcon, () => back(), true);
  // The crumb is the project on a board, "In review" on a set whose review is known, and the board in a section.
  const breadcrumb = control(boardBar, 'Project', 'design-project-crumb', '', () => {
    const kind = active.scope.kind;
    if (kind === 'section') showSections();
    else goHome(kind === 'set' ? undefined : active.project.id);
  });
  const divider = add(boardBar, 'span', 'design-crumb-divider', '/');
  divider.setAttribute('aria-hidden', 'true');
  const boardTitle = add(boardBar, 'strong', 'design-board-title');
  // A set says how much of its board it is and offers the rest.
  const setCount = add(boardBar, 'span', 'design-set-count');
  const wholeBoard = control(boardBar, 'Whole board', 'design-whole', 'Whole board', () => openWhole());
  const actions = options.embedded ? null : add(bar, 'div', 'design-card-actions');
  if (actions) {
    if (options.onFullScreen) control(actions, 'Full screen', 'design-icon design-full', fullIcon, options.onFullScreen, true);
    if (options.onClose) control(actions, 'Close', 'design-icon', closeIcon, options.onClose, true);
  }
  const home = add(root, 'div', 'design-home');
  const pull = add(home, 'div', 'design-pull');
  pull.setAttribute('aria-hidden', 'true');
  const homeContents = add(home, 'div', 'design-home-contents');
  const sectionList = add(root, 'div', 'design-sections');
  sectionList.setAttribute('role', 'list');
  sectionList.setAttribute('aria-label', 'Sections');
  sectionList.tabIndex = -1;
  const board = add(root, 'div', 'design-board');
  const drawing = add(board, 'div', 'design-drawing');
  const update = add(board, 'div', 'design-update design-pill');
  update.hidden = true;
  add(update, 'span', '', 'New version');
  control(update, 'Show new version', '', 'Show', showUpdate);
  // On the phone layout a set's count and Whole board float at the top of the canvas.
  const setPill = add(board, 'div', 'design-set-pill design-pill');
  const setPillCount = add(setPill, 'span');
  control(setPill, 'Whole board', '', 'Whole board', () => openWhole());
  // Under a set whose review is known: its answer, as the Questions card offers it.
  const answer = add(root, 'div', 'design-answer');
  sectionList.hidden = setPill.hidden = answer.hidden = true;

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

  // The open design reviews whose board is in the library, newest first; with a project filter, that project's.
  function openReviews(project = null) {
    if (!reviews || !catalog) return [];
    return reviews.list().filter(review => (!project || review.project_id === project) &&
      (review.revision_id || getDesignTarget(catalog.projects, { project_id: review.project_id, design_id: review.design_id }).design))
      .sort((a, b) => (Date.parse(b.created_at) || 0) - (Date.parse(a.created_at) || 0));
  }

  // A review's picture is the screens it asks about, from the card's own pictures: the first, or three phone screens.
  function renderReviewTile(parent, review) {
    const { design } = getDesignTarget(catalog.projects, { project_id: review.project_id, design_id: review.design_id });
    const tile = control(parent, review.title, 'design-tile design-review-tile', '', () => openReview(review));
    tile.dataset.question = review.id;
    const pictures = add(tile, 'div', 'design-tile-pictures');
    const shapes = review.screens.filter(screen => screen.w > 0 && screen.h > 0);
    const tall = !!shapes[0] && phoneScreen(shapes[0]);
    pictures.classList.toggle('is-phone', tall);
    for (const screen of tall ? shapes.filter(phoneScreen).slice(0, 3) : review.screens.slice(0, 1)) {
      const picture = reviews.picture(screen.blob, screen.title, 'design-tile-still');
      if (tall) picture.style.aspectRatio = screen.w + ' / ' + screen.h;
      pictures.append(picture);
    }
    add(pictures, 'span', 'design-review-count', String(review.screens.length)).setAttribute('aria-label', count(review.screens.length, 'screen'));
    const name = add(tile, 'span', 'design-tile-name');
    add(name, 'span', 'design-unread design-asks').setAttribute('aria-label', 'In review');
    add(name, 'span', '', review.title);
    const asked = relativeTime(review.created_at, Date.now());
    add(tile, 'span', 'design-tile-meta', (design?.title ?? review.design_id) + (asked ? ' · ' + asked : ''));
  }

  // Everything a tile draws or opens: a later list can bring a question's date, title or screens.
  function reviewSignature() {
    return JSON.stringify(openReviews().map(review => [review.id, review.title, review.created_at, review.project_id, review.design_id, review.revision_id,
      review.screens.map(screen => [screen.view_id, screen.title, screen.blob?.sha, screen.w, screen.h])]));
  }

  function renderReviewRow(parent, list) {
    if (!list.length) return false;
    const heading = add(parent, 'h2', 'design-project-title design-review-title', 'In review');
    add(heading, 'small', '', String(list.length));
    const row = add(parent, 'div', 'design-grid design-reviews');
    for (const review of list) renderReviewTile(row, review);
    return true;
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
    if (pinnedTarget && !active) {
      const message = add(homeContents, 'div', 'design-empty');
      add(message, 'p', '', pinnedFailure || 'Loading saved design revision…').setAttribute('role', 'status');
      if (pinnedFailure) {
        const current = getDesignTarget(catalog?.projects ?? [], pinnedTarget);
        if (current.design) {
          const label = 'Open current board: ' + current.design.title;
          control(message, label, 'design-current-board', label, () => {
            pinnedTarget = null;
            pinnedFailure = '';
            owner = null;
            openDesign(current.project, current.design, null);
          });
        }
        control(message, 'Try again', '', 'Try again', () => { pinnedFailure = ''; renderHome(); void refresh(); });
        control(message, 'Back to designs', '', 'Back to designs', () => goHome());
      }
      return;
    }
    if (notice) add(homeContents, 'p', 'design-notice', notice).setAttribute('role', 'status');
    if (!catalog) {
      const message = add(homeContents, 'div', 'design-empty');
      add(message, 'p', '', failed ? 'Design did not load' : 'Loading…').setAttribute('role', 'status');
      if (failed) control(message, 'Try again', '', 'Try again', () => { failed = false; renderHome(); void refresh(); });
      return;
    }
    const state = homeData.content(projectFilter, query);
    reviewRow = reviewSignature();
    if (state.empty) add(homeContents, 'p', 'design-empty', 'No designs yet.');
    else if (!state.matches.length) add(homeContents, 'p', 'design-empty', 'Nothing matches “' + query.trim() + '”.');
    else if (state.searching) {
      const grid = add(homeContents, 'div', 'design-grid');
      for (const { project, item } of state.matches) renderTile(grid, project, item, !state.project);
    } else if (state.project) {
      if (renderReviewRow(homeContents, openReviews(state.project.id))) add(homeContents, 'h2', 'design-project-title', 'Boards');
      const grid = add(homeContents, 'div', 'design-grid');
      for (const { project, item } of state.matches) renderTile(grid, project, item, false);
    } else {
      renderReviewRow(homeContents, openReviews());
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
    const scope = active?.scope.kind;
    homeBar.hidden = !!active || !!pinnedTarget;
    home.hidden = !!active;
    boardBar.hidden = !active;
    board.hidden = !active || scope === 'sections';
    sectionList.hidden = scope !== 'sections';
    renderBar();
    if (!active) { setPill.hidden = true; return; }
    const { project, design } = active;
    const review = knownReview();
    const crumb = scope === 'set' ? (review ? 'In review' : '') : scope === 'section' ? design.title : scope === 'sections' ? '' : project.title;
    breadcrumb.textContent = crumb;
    breadcrumb.setAttribute('aria-label', crumb);
    breadcrumb.title = crumb;
    breadcrumb.hidden = divider.hidden = !crumb;
    // A section names its board on the phone layout too; a board's project and a set's "In review" do not show there.
    breadcrumb.classList.toggle('is-kept', scope === 'section');
    divider.classList.toggle('is-kept', scope === 'section');
    boardTitle.textContent = scope === 'set' ? review?.title ?? design.title : scope === 'section' ? active.scope.section.title : design.title;
    const counted = scope === 'set' ? active.shown.nodes.length + ' of ' + count(boardScreens(design).length, 'screen') : '';
    setCount.textContent = setPillCount.textContent = counted;
    setCount.hidden = wholeBoard.hidden = !counted || phone();
    setPill.hidden = !counted || !phone();
  }

  // The open review a shown set belongs to, from the owner and the latest open questions each time: a card's or
  // a tile's question while it is open; for an address, the one open review whose screens are exactly the set,
  // and only while that is still the owner. Two matches, or a match that is not the owner, know no review; the
  // set never passes to another. A question answered, sent to Later or dismissed is no longer open.
  function knownReview() {
    if (!reviews || !owner || active?.scope.kind !== 'set' || owner.ids?.join(',') !== active.scope.ids.join(',')) return null;
    if (owner.origin === 'address') {
      const match = addressMatch();
      return match?.id === owner.id ? match : null;
    }
    return reviews.list().find(candidate => candidate.id === owner.id &&
      (!pinnedTarget || candidate.revision_id === pinnedTarget.revision_id)) ?? null;
  }

  function addressMatch() {
    const { project, design, scope } = active;
    return reviewOf(reviews.list(), { project_id: project.id, design_id: design.id, view_ids: scope.ids,
      ...(pinnedTarget ? { revision_id: pinnedTarget.revision_id } : {}) });
  }

  // An address names no question: its set is owned by the one open review whose screens are exactly the set.
  function addressOwner() {
    if (!reviews || active?.scope.kind !== 'set') return null;
    const { project, design, scope } = active;
    const review = addressMatch();
    return review && { id: review.id, origin: 'address', project_id: project.id, design_id: design.id, ids: [...scope.ids] };
  }

  // The board's date in the latest listing, which may be newer than the board shown. A listing without it, or
  // without the board, has no readable date: the question's flag decides then, not the date the board drew with.
  function listedChange(set) {
    return (catalog && getDesignTarget(catalog.projects, { project_id: set.project.id, design_id: set.design.id }).design?.changed_at) || undefined;
  }

  // The same set: the same screens in the same order of the same board, at any revision or layout.
  function sameSet(a, b) {
    return a?.scope.kind === 'set' && b?.scope.kind === 'set' && a.project.id === b.project.id &&
      a.design.id === b.design.id && a.scope.ids.join(',') === b.scope.ids.join(',');
  }

  // What the address names: a set while one is shown, the board alone in a section or its list. It carries
  // the owner, which is not part of the address.
  function navigate(current) {
    const target = active ? { project_id: active.project.id, design_id: active.design.id } : pinnedTarget && { ...pinnedTarget };
    const scope = active?.scope.kind;
    if (target && pinnedTarget) target.revision_id = pinnedTarget.revision_id;
    if (target && current && scope !== 'section' && scope !== 'sections') target.view_id = current;
    if (scope === 'set') target.view_ids = [...active.scope.ids];
    if (target && owner) target.owner = { ...owner, ids: owner.ids && [...owner.ids] };
    options.onNavigate?.(target);
  }

  // `want` is what to open the board as: { set: { ids } }, { section } with the section's node or, from Show,
  // its title, or { whole: true } for the canvas of a large board on the phone layout. A set with none of its
  // screens on the board opens as the board would without it. `want.owner` ({ id, origin, ids }) is an explicit
  // open's owner; without one the owner stays while this is its board and its set or no set.
  function openDesign(project, design, screen, previous = null, focus = true, want = {}) {
    notice = '';
    requestedTarget = undefined;
    if (!pinnedTarget) markSeen(project, design);
    canvas?.destroy();
    canvas = null;
    setPopup(null);
    update.hidden = true;
    let shown = design, scope = { kind: 'board', whole: !!want.whole };
    const set = want.set && setDesign(design, want.set.ids, phone());
    if (set) {
      shown = set;
      scope = { kind: 'set', ids: [...want.set.ids], phone: phone() };
    } else if (!want.whole && (want.section !== undefined || !screen) && isSectioned(design, phone())) {
      const section = typeof want.section === 'string' ? sectionByTitle(design, want.section)
        : design.nodes.includes(want.section) ? want.section : null;
      if (section) { shown = sectionDesign(design, section); scope = { kind: 'section', section }; }
      else scope = { kind: 'sections' };
    }
    active = { project, design, shown, scope };
    update.hidden = !pendingUpdate();
    if (want.owner) owner = { id: want.owner.id, origin: want.owner.origin, project_id: project.id, design_id: design.id, ids: want.owner.ids ? [...want.owner.ids] : null };
    else if (owner && (owner.project_id !== project.id || owner.design_id !== design.id ||
      (scope.kind === 'set' && owner.ids?.join(',') !== scope.ids.join(',')))) owner = null;
    if (!owner) owner = addressOwner();
    const current = screen && shown.nodes.some(node => node.type === 'screen' && node.view === screen.view) ? screen.view : undefined;
    renderMode();
    if (scope.kind === 'sections') {
      renderSections();
      paintAnswer();
      navigate();
      if (focus) sectionList.focus({ preventScroll: true });
      return;
    }
    canvas = mountDesignCanvas(drawing, {
      project, design: shown, phone, fetch,
      screenId: current,
      camera: previous?.camera,
      overview: previous?.overview,
      onBack: () => back(),
      onScreenChange: navigate,
    });
    paintAnswer();
    // A single-screen board opens with its screen current, but its board
    // address stays canonical until the reader selects that screen.
    navigate(current);
    if (focus) canvas.focus();
  }

  // A large board on the phone layout: one row per section in board order, then the whole board.
  function renderSections() {
    sectionList.replaceChildren();
    const { project, design } = active;
    const views = viewsOf(project);
    const row = (title, screens, choose, whole) => {
      const item = control(sectionList, title, 'design-section-row' + (whole ? ' is-whole' : ''), '', choose);
      item.setAttribute('role', 'listitem');
      if (!whole) {
        const pictures = add(item, 'span', 'design-section-pictures');
        const tall = !!screens[0] && phoneScreen(screens[0]);
        pictures.classList.toggle('is-phone', tall);
        for (const screen of tall ? screens.filter(phoneScreen).slice(0, 3) : screens.slice(0, 1)) {
          const url = designThumbnailUrl(project, views.get(screen.view));
          if (!url) continue;
          const image = add(pictures, 'img');
          image.alt = '';
          image.src = url;
          image.loading = 'lazy';
          image.decoding = 'async';
        }
      }
      const words = add(item, 'span', 'design-section-words');
      add(words, 'b', '', title);
      add(words, 'small', '', count(screens.length, 'screen'));
      item.insertAdjacentHTML('beforeend', nextIcon);
    };
    for (const { section, screens } of sectionGroups(design)) {
      row(section.title, screens, () => openDesign(project, design, null, null, true, { section }));
    }
    row('Whole board', boardScreens(design), () => openWhole(), true);
    sectionList.scrollTop = 0;
  }

  function showSections() {
    if (!active) return;
    openDesign(active.project, active.design);
  }

  // Back and Escape from the overview: a section returns to its list, anything else to Home.
  function back() {
    const snapshot = canvas?.snapshot();
    if (pinnedTarget && snapshot?.current && !snapshot.overview && active.scope.kind !== 'section') {
      canvas.overviewBoard();
      // A single-screen canvas keeps its current frame in the overview.
      if (canvas.snapshot().current) navigate();
      return;
    }
    if (active?.scope.kind === 'section') showSections();
    else goHome();
  }

  // The whole board, on the same screen with the camera on it; never the list of sections.
  function openWhole() {
    if (!active) return;
    const at = canvas?.snapshot().current;
    const screen = at ? boardScreens(active.design).find(node => node.view === at) : null;
    openDesign(active.project, active.design, screen, null, true, { whole: true });
  }

  // A review chosen on Home opens as its set with its answer, without the Questions card. A review with
  // none of its screens left on the board opens its question there instead.
  function openReview(review) {
    const { project, design } = getDesignTarget(catalog.projects, { project_id: review.project_id, design_id: review.design_id });
    const ids = review.screens.map(screen => screen.view_id);
    if (review.revision_id) {
      request?.abort();
      request = null;
      pinnedTarget = { project_id: review.project_id, design_id: review.design_id, revision_id: review.revision_id, view_ids: ids };
      pinnedFailure = '';
      owner = { id: review.id, origin: 'tile', project_id: review.project_id, design_id: review.design_id, ids };
      renderMode();
      renderHome();
      navigate();
      void refresh();
      return;
    }
    if (!design || !setDesign(design, ids, phone())) { reviews.openQuestion(review.id); return; }
    openDesign(project, design, null, null, true, { set: { ids }, owner: { id: review.id, origin: 'tile', ids } });
  }

  // The answer bar belongs to a set whose review is known, and to that set only: anywhere else it leaves,
  // even with its receipt showing. The same set shown again, on a newer board or another layout, keeps it
  // and it reads the board shown now. While its own answer is on its way or its receipt shows it keeps
  // that question; otherwise it follows the review the set knows.
  function paintAnswer() {
    const review = knownReview();
    const set = active?.scope.kind === 'set' ? active : null;
    if (answerBar && !(sameSet(answerSet, set) && (answerBar.holding() || answerBar.id === review?.id))) {
      answerBar.destroy();
      answerBar = answerSet = null;
    }
    if (answerBar) answerSet = set;
    else if (set && review) {
      answerSet = set;
      const id = review.id, origin = owner.origin;
      answerBar = reviews.mountBar(answer, id, {
        origin,
        changedAt: () => answerSet && listedChange(answerSet),
        approvalReady: () => !pinnedTarget || !!catalog,
        openQuestion: () => reviews.openQuestion(id),
        // After the receipt: a set opened from the Questions card closes with its question; any other returns Home.
        done: () => { if (answerSet && active === answerSet && origin !== 'card') goHome(); },
      });
    }
    const shown = !!answerBar;
    if (answer.hidden === shown) {
      answer.hidden = !shown;
      // The canvas ends above the bar.
      canvas?.resize();
    }
    answerBar?.paint();
  }

  function dropAnswer() {
    answerBar?.destroy();
    answerBar = answerSet = null;
    answer.hidden = true;
  }

  // The open questions changed: Home's row, and the crumb, title and bar of a set. A set from an address
  // with no owner yet takes the review that now matches it.
  function reviewsChanged() {
    if (!lifetime) return;
    if (active?.scope.kind === 'set') {
      if (!owner && (owner = addressOwner())) navigate(canvas?.snapshot().current);
      renderMode();
      paintAnswer();
      return;
    }
    if (active || !catalog) return;
    if (reviewSignature() !== reviewRow) renderHome();
  }

  function goHome(project = projectFilter, missing = false) {
    if (active) {
      canvas?.destroy();
      canvas = null;
      home.scrollTop = 0;
    }
    dropAnswer();
    active = owner = null;
    pinnedTarget = null;
    pinnedFailure = '';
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
      if (pinnedTarget) return null;
      const latest = catalog.projects.find(project => project.id === active.project.id);
      if (latest && !latest.revision_id) return null;
      return { missing: true };
    }
    if (pinnedTarget) return project.revision_id !== pinnedTarget.revision_id ? { project, design } : null;
    return design.changed_at !== active.design.changed_at ? { project, design } : null;
  }

  // Show keeps a set, and a section while the newer board has one of that title; otherwise its list.
  function showUpdate() {
    const pending = pendingUpdate();
    if (!pending) return;
    if (pending.missing) { goHome(undefined, true); return; }
    const scope = active.scope;
    const snapshot = canvas?.snapshot() ?? null;
    const screen = snapshot && pending.design.nodes.find(node => node.type === 'screen' && node.view === snapshot.current);
    const want = scope.kind === 'set' ? { set: { ids: scope.ids } }
      : scope.kind === 'section' ? { section: scope.section.title } : { whole: scope.whole };
    pinnedTarget = null;
    pinnedFailure = '';
    openDesign(pending.project, pending.design, scope.kind === 'sections' ? null : screen, snapshot, true, want);
  }

  async function refresh() {
    if (!lifetime || request) return;
    const pending = new window.AbortController();
    request = pending;
    try {
      if (pinnedTarget && !active && !pinnedFailure) await loadPinned(pending.signal);
      if (pending.signal.aborted) return;
      const response = await fetch('/api/designs', {
        headers: etag ? { 'If-None-Match': etag } : {}, signal: pending.signal,
      });
      if (pending.signal.aborted) return;
      if (response.status === 304) {
        if (active) { update.hidden = !pendingUpdate(); paintAnswer(); }
        return;
      }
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
      if (pinnedTarget) {
        if (active) { update.hidden = !pendingUpdate(); paintAnswer(); }
        else renderHome();
      } else if (requestedTarget) {
        const found = getDesignTarget(catalog.projects, requestedTarget);
        const want = requestedTarget.view_ids ? { set: { ids: requestedTarget.view_ids } } : {};
        if (found.design) openDesign(found.project, found.design, found.screen, null, true, want);
        else goHome(undefined, true);
      } else if (active?.scope.kind === 'sections') {
        // The list holds no canvas to keep still: it follows the newer board.
        const pending = pendingUpdate();
        if (pending?.missing) goHome(undefined, true);
        else if (pending) openDesign(pending.project, pending.design, null, null, false);
      } else if (active) {
        update.hidden = !pendingUpdate();
        // The bar reads the board's date from this listing.
        paintAnswer();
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

  async function loadPinned(signal) {
    const target = pinnedTarget;
    const missing = 'This design revision is no longer available.';
    let failure = missing;
    try {
      const response = await fetch(`/api/designs/${target.project_id}/${target.revision_id}`, { signal });
      if (signal.aborted || target !== pinnedTarget) return;
      if (response.ok) {
        const manifest = await response.json();
        if (signal.aborted || target !== pinnedTarget) return;
        if (manifest?.project_id === target.project_id && manifest.revision_id === target.revision_id &&
            manifest.complete === true && Array.isArray(manifest.designs) && Array.isArray(manifest.views)) {
          const project = { id: manifest.project_id, title: manifest.title, revision_id: manifest.revision_id, manifest, designs: manifest.designs };
          const { design, screen } = getDesignTarget([project], target);
          const ids = target.view_ids ?? [];
          const views = new Set(design ? boardScreens(design).map(node => node.view) : []);
          if (design && (!target.view_id || screen) && ids.every(id => views.has(id)) &&
              (!target.view_id || !ids.length || ids.includes(target.view_id))) {
            openDesign(project, design, screen, null, true, ids.length ? { set: { ids } } : {});
            return;
          }
          failure = 'The requested board or screen is unavailable in this design revision.';
        }
      } else if (response.status !== 404) failure = 'Saved design revision did not load.';
    } catch (error) {
      failure = 'Saved design revision did not load.';
    }
    if (!signal.aborted && target === pinnedTarget) {
      pinnedFailure = failure;
      renderHome();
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
    // A set is laid out for the layout it opened in, and sections are a phone layout's.
    const scope = active?.scope;
    if (scope?.kind === 'set' && scope.phone !== phone()) {
      const snapshot = canvas?.snapshot();
      const screen = snapshot?.current && !(pinnedTarget && snapshot.overview) ? boardScreens(active.design).find(node => node.view === snapshot.current) : null;
      openDesign(active.project, active.design, screen, null, false, { set: { ids: scope.ids } });
      return;
    }
    if ((scope?.kind === 'sections' || scope?.kind === 'section') && !phone()) {
      openDesign(active.project, active.design, null, null, false, { whole: true });
      return;
    }
    if (active) renderMode();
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
    const snapshot = canvas?.snapshot();
    if (event.key === 'Escape' && pinnedTarget && snapshot?.current && !snapshot.overview && active.scope.kind === 'set' && active.shown.nodes.length === 1) {
      back();
      return true;
    }
    // The list of sections, and a set of one screen, go Home on Escape.
    if (event.key === 'Escape' && (active?.scope.kind === 'sections' || active?.scope.kind === 'set' && active.shown.nodes.length === 1)) {
      goHome();
      return true;
    }
    return canvas?.handleKey(event.key) ?? false;
  }

  // `context` is the owner a question card opens Design with: { review, origin = 'card', view_ids = the target's }.
  function open(target = null, context = null) {
    close();
    lifetime = new window.AbortController();
    const signal = lifetime.signal;
    root.dataset.designView = options.embedded ? 'embed' : 'workspace';
    pinnedTarget = target?.revision_id ? { ...target } : null;
    requestedTarget = pinnedTarget ? null : target;
    // Opened from a question card, Design belongs to that question from now; from an address, to the review
    // its set matches once it shows.
    owner = context?.review && target ? {
      id: context.review, origin: context.origin ?? 'card', project_id: target.project_id, design_id: target.design_id,
      ids: context.view_ids ? [...context.view_ids] : target.view_ids ? [...target.view_ids] : null,
    } : null;
    if (reviews) unsubscribeReviews = reviews.subscribe(reviewsChanged);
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
    if (!target || pinnedTarget) navigate();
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
    unsubscribeReviews?.();
    unsubscribeReviews = null;
    dropAnswer();
    sectionList.replaceChildren();
    reviewRow = '';
    active = owner = catalog = homeData = etag = requestedTarget = null;
    pinnedTarget = null;
    pinnedFailure = '';
    failed = false;
    notice = '';
    clearSearch();
    projectFilter = pullStart = null;
    home.scrollTop = 0;
    setPopup(null);
    setPull(0);
  }

  return { open, close, refresh, handleKey, owner: () => owner && { ...owner, ids: owner.ids && [...owner.ids] } };
}

module.exports = { createDesignViewer, relativeTime };
