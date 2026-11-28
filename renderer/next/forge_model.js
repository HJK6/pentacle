'use strict';

const { renderDetails } = require('./forge_details');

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
  const { onStep, fetch, load = loadViewer } = options;
  const document = root.ownerDocument;
  const window = document.defaultView;
  let current, viewer, request, explode = 0;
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
  const details = add(root, 'aside', 'forge-details');
  const view = () => current.model.views[current.index];

  function setViewsOpen(next) {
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
  }

  function setPhone(next) {
    phone = next;
    details.hidden = !phone && !detailsOpen;
  }

  function toggleDetails() {
    if (phone) return false;
    detailsOpen = !detailsOpen;
    details.hidden = !detailsOpen;
    return true;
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
        up: current.model.sheet.up, view: selected, bytes, theme: forgeTheme(window, root),
      });
      if (explode) viewer.explode(explode);
      if (camera) viewer.restore(camera);
      scale.textContent = viewer.gridStep + ' mm';
      scale.hidden = false;
      picture.hidden = true;
      root.dataset.mesh = 'ready';
    } catch {
      if (signal.aborted) return;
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
    renderDetails(dom, details, model.sheet, selected);
    setPhone(phone);
    void loadMesh(camera);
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
      current = null;
      picture.removeAttribute('src');
      setViewsOpen(false);
      detailsOpen = true;
    },
    snapshot: () => viewer?.snapshot(),
    setPhone, toggleDetails, setViewsOpen, step, toggleExplode,
    showEverything() { viewer?.fit(); return !!current; },
    get detailsOpen() { return detailsOpen; },
    get viewsOpen() { return viewsOpen; },
  };
}

module.exports = { createForgeModel, forgeTheme };
