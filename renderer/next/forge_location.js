'use strict';

const { parseForgeRoute } = require('../../lib/forge_routes.cjs');

function buildForgePath(target, mode) {
  const prefix = mode === 'embed' ? '/next/embed/forge' : '/next/forge';
  if (!target) return prefix;
  const { project_id, model_id, view_id } = target;
  if (typeof project_id !== 'string' || typeof model_id !== 'string' ||
      (view_id !== undefined && typeof view_id !== 'string')) return null;
  const path = [prefix, project_id, model_id, ...(view_id === undefined ? [] : [view_id])].join('/');
  const parsed = parseForgeRoute(path)?.target;
  return parsed?.project_id === project_id && parsed?.model_id === model_id && parsed?.view_id === view_id
    ? path : null;
}

function initialForgeRoute(window, mode) {
  const path = window.location.pathname + window.location.search;
  const route = parseForgeRoute(path);
  if (route?.mode !== mode) return null;
  if (window.location.hash) window.history.replaceState(window.history.state, '', path);
  return route;
}

function replaceForgeAddress(window, target, mode) {
  const path = buildForgePath(target, mode);
  if (path && path !== window.location.pathname + window.location.search + window.location.hash) {
    window.history.replaceState(window.history.state, '', path);
  }
}

module.exports = { buildForgePath, initialForgeRoute, replaceForgeAddress };
