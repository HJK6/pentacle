'use strict';

const { dashboardHome } = require('./dashboard_home');

function forgeHome(catalog) {
  return dashboardHome(catalog.projects.map(project => ({ ...project, items: project.models })), {
    updated: model => model.sheet.updated, id: model => model.sheet.id, title: model => model.sheet.title,
  });
}

function resolveForgeTarget(catalog, target) {
  const project = catalog.projects.find(entry => entry.id === target.project_id);
  const model = project?.models.find(entry => entry.sheet.id === target.model_id);
  if (!model) return null;
  const requested = model.views.findIndex(view => view.id === target.view_id);
  return { project, model, index: Math.max(0, requested), explicitView: requested !== -1 || target.view_id !== undefined };
}

function age(updated, now) {
  const today = new Date(now).toISOString().slice(0, 10);
  const days = (Date.parse(today) - Date.parse(updated)) / 86_400_000;
  return days < 1 ? 'today' : days < 14 ? days + 'd ago' : Math.round(days / 7) + 'w ago';
}

module.exports = { forgeHome, resolveForgeTarget, age };
