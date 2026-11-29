'use strict';

const { createForgeViewer } = require('./forge_viewer');
const { initialForgeRoute, replaceForgeAddress } = require('./forge_location');

document.documentElement.dataset.theme = 'cosmic';
const route = initialForgeRoute(window, 'embed');
if (route) {
  const root = document.getElementById('app');
  root.className = 'forge-card forge-embed';
  const viewer = createForgeViewer(root, {
    embedded: true,
    onNavigate: target => replaceForgeAddress(window, target, 'embed'),
  });
  document.addEventListener('keydown', event => {
    if (viewer.handleKey(event)) event.preventDefault();
  });
  window.addEventListener('pagehide', event => {
    if (!event.persisted) viewer.close();
  });
  void viewer.open(route.target);
}
