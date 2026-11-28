'use strict';

const { partSize, renderDetails } = require('./forge_details');
const { placeForgeLabel } = require('./forge_label');

const viewerLoads = new WeakMap();

function loadViewer(window) {
  if (window.PentacleModelViewer) return Promise.resolve(window.PentacleModelViewer);
  if (!viewerLoads.has(window)) {
    const ready = new Promise((resolve, reject) => {
      const script = window.document.createElement('script');
      script.src = '/next/model-viewer.bundle.js';
      script.onload = () => {
        script.remove();
        if (window.PentacleModelViewer) resolve(window.PentacleModelViewer);
        else reject(new Error('Forge renderer unavailable'));
      };
      script.onerror = () => { script.remove(); reject(new Error('Forge renderer unavailable')); };
      window.document.head.append(script);
    }).catch(error => {
      viewerLoads.delete(window);
      throw error;
    });
    viewerLoads.set(window, ready);
  }
  return viewerLoads.get(window);
}

function forgeTheme(window, element) {
  const style = window.getComputedStyle(element);
  return Object.fromEntries(['background', 'grid', 'outline', 'edge'].map(name =>
    [name, style.getPropertyValue('--forge-view-' + name).trim()]));
}

function createForgeModel(root, dom, options) {
  const { add, button } = dom;
  const { onStep, onPick, onOpenViews, fetch, load = loadViewer } = options;
  const document = root.ownerDocument;
  const window = document.defaultView;
  let current, viewer, request, explode = 0, selected = null;
  let hidden = new Set();
  let detailsOpen = true, phone = false, viewsOpen = false;
  const well = add(root, 'div', 'forge-well');
  const picture = add(well, 'img', 'forge-picture');
  picture.alt = '';
  const drawing = add(well, 'div', 'forge-drawing');
  const scale = add(well, 'div', 'forge-scale');
  scale.hidden = true;
  const stepper = add(well, 'div', 'forge-pill forge-stepper');
  button(stepper, 'Previous view', 'forge-icon', () => step(-1), 'back');
  const viewName = button(stepper, '', 'forge-view-name', () => setViewsOpen(!viewsOpen));
  button(stepper, 'Next view', 'forge-icon', () => step(1), 'next');
  const viewList = add(well, 'div', 'forge-view-list');
  const tools = add(well, 'div', 'forge-pill forge-tools');
  const explodeButton = button(tools, 'Pull apart', 'forge-icon', toggleExplode, 'explode');
  const slider = add(tools, 'input', 'forge-explode');
  slider.type = 'range';
  slider.min = '0.05';
  slider.max = '1';
  slider.step = '0.01';
  slider.setAttribute('aria-label', 'How far apart');
  slider.addEventListener('input', () => setExplode(Number(slider.value)));
  button(tools, 'Show everything', 'forge-icon', () => viewer?.fit(), 'fit');
  const error = add(well, 'div', 'forge-mesh-error');
  add(error, 'p', '', 'This model did not load');
  button(error, 'Try again', 'forge-retry', () => { void loadMesh(); });
  const label = add(well, 'div', 'forge-part-label');
  label.hidden = true;
  const dot = add(well, 'i', 'forge-part-dot');
  dot.hidden = true;
  const details = add(root, 'aside', 'forge-details');
  const view = () => current.model.views[current.index];
  const picked = () => selected;

  function setViewsOpen(next) {
    if (next) onOpenViews?.();
    viewsOpen = next;
    viewList.hidden = !next;
    viewName.setAttribute('aria-expanded', String(next));
  }

  function step(delta) {
    const length = current?.model.views.length ?? 0;
    if (length < 2) return false;
    onStep((current.index + delta + length) % length);
    return true;
  }

  function canExplode() { return view().parts?.some(part => part.explode?.some(Boolean)); }

  function setExplode(amount) {
    explode = amount;
    slider.hidden = !amount;
    slider.value = String(amount || 1);
    explodeButton.setAttribute('aria-pressed', String(!!amount));
    viewer?.explode(amount);
  }

  function toggleExplode() {
    if (!current || !canExplode()) return false;
    setExplode(explode ? 0 : 1);
    return true;
  }

  function resize() {
    viewer?.resize(well.clientWidth, well.clientHeight);
    positionLabel();
  }

  function setPhone(next) {
    phone = next;
    details.hidden = !phone && !detailsOpen;
    renderSelection();
  }

  function toggleDetails() {
    if (phone) return false;
    detailsOpen = !detailsOpen;
    details.hidden = !detailsOpen;
    window.requestAnimationFrame(positionLabel);
    return true;
  }

  function positionLabel() {
    if (!selected || phone || !viewer) { label.hidden = dot.hidden = true; return; }
    const box = viewer.projectedPartBox(selected.id, selected.copy);
    const width = well.clientWidth, height = well.clientHeight;
    label.hidden = dot.hidden = !box || box.right < 0 || box.bottom < 0 || box.left > width || box.top > height;
    if (label.hidden) return;
    const position = placeForgeLabel(box, { width, height }, { width: label.offsetWidth, height: label.offsetHeight });
    label.style.left = position.left + 'px';
    label.style.top = position.top + 'px';
    dot.style.left = Math.min(width, Math.max(0, (box.left + box.right)/2)) + 'px';
    dot.style.top = Math.min(height, Math.max(0, (box.top + box.bottom)/2)) + 'px';
  }

  function renderSelection({ scroll = false } = {}) {
    if (!current) return;
    const part = view().parts?.find(part => part.id === selected?.id);
    const detailsScroll = details.scrollTop;
    renderDetails(dom, details, current.model.sheet, view(), {
      selected: selected?.id, hidden, onSelect: id => pick(selected?.id === id && selected.copy === undefined ? null : { id }),
      onHide: toggleHidden, onShowAll: showAll,
    });
    details.scrollTop = detailsScroll;
    if (scroll && !phone) details.querySelector('.forge-part-choice[aria-pressed=true]')?.scrollIntoView?.({ block: 'nearest' });

    label.replaceChildren();
    if (part) {
      const head = add(label, 'div', 'forge-label-head');
      const swatch = add(head, 'i', 'forge-swatch');
      swatch.style.backgroundColor = part.color;
      add(head, 'b', '', part.name);
      button(head, 'Hide', 'forge-icon', hidePicked, 'eyeOff');
      button(head, 'Show only this', 'forge-icon', solo, 'solo');
      button(head, 'Close part', 'forge-icon', () => pick(null), 'close');
      add(label, 'p', '', part.about);
      if (part.dimensions?.length || part.material) add(label, 'small', '', [partSize(part) && partSize(part) + ' mm', part.material].filter(Boolean).join(' · '));
    }
    positionLabel();
  }

  function pick(hit) {
    if (hit && hidden.has(hit.id)) return;
    selected = hit;
    if (hit) {
      setViewsOpen(false);
      onPick?.();
    }
    renderSelection({ scroll: !!hit });
    viewer?.select(hit?.id, hit?.copy);
  }

  function toggleHidden(id) {
    if (hidden.has(id)) hidden.delete(id);
    else hidden.add(id);
    if (selected?.id === id && hidden.has(id)) pick(null);
    else renderSelection();
    viewer?.hideParts(hidden);
  }

  function hidePicked() {
    if (!selected) return false;
    toggleHidden(selected.id);
    return true;
  }

  function solo() {
    if (!selected) return;
    hidden = new Set(view().parts.filter(part => part.id !== selected.id).map(part => part.id));
    renderSelection();
    viewer?.hideParts(hidden);
    viewer?.fit();
  }

  function showAll() {
    hidden.clear();
    renderSelection();
    viewer?.hideParts(hidden);
    viewer?.fit();
  }

  function stopMesh() {
    request?.abort();
    request = null;
    viewer?.dispose();
    viewer = null;
    drawing.replaceChildren();
  }

  async function loadMesh(camera) {
    stopMesh();
    const selected = view();
    const controller = new window.AbortController();
    const { signal } = controller;
    request = controller;
    picture.hidden = !selected.picture_url;
    if (selected.picture_url) picture.src = selected.picture_url;
    scale.hidden = true;
    error.hidden = true;
    root.dataset.mesh = 'pending';
    try {
      const [core, bytes] = await Promise.all([load(window), (async () => {
        const response = await fetch(selected.mesh_url, { signal });
        if (!response.ok) throw new Error('Model media unavailable');
        return response.arrayBuffer();
      })()]);
      if (signal.aborted) return;
      const canvas = add(drawing, 'canvas', 'forge-canvas');
      canvas.setAttribute('aria-label', '3D model');
      canvas.tabIndex = 0;
      canvas.width = Math.max(1, well.clientWidth);
      canvas.height = Math.max(1, well.clientHeight);
      viewer = core.openModelViewer(canvas, {
        up: current.model.sheet.up, view: selected, bytes, theme: forgeTheme(window, root), onDraw: positionLabel, onPick: pick,
      });
      if (hidden.size) viewer.hideParts(hidden);
      if (explode) viewer.explode(explode);
      if (camera) viewer.restore(camera);
      if (picked()) viewer.select(picked().id, picked().copy);
      scale.textContent = viewer.gridStep + ' mm';
      scale.hidden = false;
      picture.hidden = true;
      root.dataset.mesh = 'ready';
    } catch {
      if (signal.aborted) return;
      viewer?.dispose();
      viewer = null;
      drawing.replaceChildren();
      error.hidden = false;
      root.dataset.mesh = 'error';
    } finally {
      if (request === controller) request = null;
    }
  }

  function show(target, camera) {
    current = target;
    const { model, index } = current;
    stepper.hidden = model.views.length < 2;
    const selected = view();
    viewName.textContent = selected.title;
    add(viewName, 'small', '', (index + 1) + ' / ' + model.views.length);
    setViewsOpen(false);
    viewList.replaceChildren();
    model.views.forEach((item, i) => {
      const row = button(viewList, item.title, 'forge-menu-row', () => {
        setViewsOpen(false);
        if (i !== index) onStep(i);
      });
      row.setAttribute('aria-pressed', String(i === index));
      const count = item.parts?.length ?? 0;
      add(row, 'small', '', count + (count === 1 ? ' part' : ' parts'));
    });
    explodeButton.hidden = !canExplode();
    explode = 0;
    slider.hidden = true;
    explodeButton.setAttribute('aria-pressed', 'false');
    hidden = new Set();
    clearPick();
    setPhone(phone);
    void loadMesh(camera);
  }

  function clearPick() {
    const hadPick = !!selected;
    selected = null;
    viewer?.select(null);
    renderSelection();
    return hadPick;
  }

  const observer = new window.ResizeObserver(resize);
  const themes = new window.MutationObserver(() => viewer?.setTheme(forgeTheme(window, root)));
  return {
    show(target, camera) {
      observer.observe(well);
      themes.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] });
      show(target, camera);
    },
    clear() {
      observer.disconnect();
      themes.disconnect();
      stopMesh();
      current = selected = null;
      picture.removeAttribute('src');
      setViewsOpen(false);
      detailsOpen = true;
    },
    snapshot: () => viewer?.snapshot(),
    setPhone, toggleDetails, setViewsOpen, step, toggleExplode, clearPick, hidePicked,
    enterHeadset(xr) { return viewer?.enterXR(xr); },
    showEverything() { viewer?.fit(); return !!current; },
    get detailsOpen() { return detailsOpen; },
    get viewsOpen() { return viewsOpen; },
  };
}

module.exports = { createForgeModel, forgeTheme };
