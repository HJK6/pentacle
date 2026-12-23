'use strict';
const idPattern = /^[a-z0-9][a-z0-9-]{0,79}$/;
const revisionPattern = /^[a-f0-9]{64}$/;

function acceptedDesigns(history, catalog) {
  if (catalog?.schema !== 'design-catalog.v1' || !Array.isArray(catalog.projects)) return [];
  const reviews = new Set(), results = [];
  for (const row of history) {
    if (row.sourceMissing) continue;
    const m = row.milestone;
    if (!m || typeof m.question_id !== 'string' || !m.question_id || !revisionPattern.test(m.revision_id)) continue;
    const key = JSON.stringify([m.question_id, m.revision_id]);
    if (m.kind === 'design_review') reviews.add(key);
    if (m.kind === 'design_result' && m.outcome === 'approved') results.push({ ...m, key, happenedAt: row.happenedAt });
  }
  results.sort((a, b) => Date.parse(b.happenedAt) - Date.parse(a.happenedAt) || a.key.localeCompare(b.key));
  const accepted = new Map();
  for (const result of results) {
    if (!reviews.has(result.key) || accepted.has(result.key)) continue;
    const matches = catalog.projects.filter(project => project?.sync === 'verified' && idPattern.test(project.id)
      && Array.isArray(project.revisions) && project.revisions.filter(r => r?.revision_id === result.revision_id && r.complete === true).length === 1);
    if (matches.length === 1) accepted.set(result.key, { questionId: result.question_id, revisionId: result.revision_id, projectId: matches[0].id, title: matches[0].title });
  }
  return [...accepted.values()];
}
function acceptedDesign(history, catalog) {
  return acceptedDesigns(history, catalog)[0] || null;
}
function reviewDesign(reply, requestId, target, threadId) {
  const question = reply?.question, card = question?.envelope?.card;
  const design = card?.design;
  if (reply?.type !== 'prompt.status.ok' || reply.request_id !== requestId || question?.question_id !== target.questionId
    || question.current_thread_id !== threadId || card?.kind !== 'review' || card.subkind === 'report'
    || design?.revision_id !== target.revisionId || design.project_id !== target.projectId || !idPattern.test(design.design_id)
    || !Array.isArray(design.screens) || !design.screens.length || !design.screens.every(s => idPattern.test(s?.view_id)) || new Set(design.screens.map(s => s.view_id)).size !== design.screens.length) return null;
  return design;
}
function retainedScreens(manifest, design) {
  if (manifest?.project_id !== design.project_id || manifest.revision_id !== design.revision_id || manifest.complete !== true
    || !Array.isArray(manifest.designs) || !Array.isArray(manifest.views)) return null;
  const boards = manifest.designs.filter(b => b.id === design.design_id);
  if (boards.length !== 1 || !Array.isArray(boards[0].nodes)) return null;
  const screens = [];
  for (const screen of design.screens) {
    if (boards[0].nodes.filter(n => n.type === 'screen' && n.view === screen.view_id).length !== 1) return null;
    const views = manifest.views.filter(v => v.id === screen.view_id);
    if (views.length !== 1 || !views[0].screenshots?.some(s => typeof s.path === 'string' && s.path.endsWith('.png'))) return null;
    screens.push({ title: screen.title || views[0].title, url: ['/design-media', design.project_id, design.revision_id, 'design-preview', design.design_id, screen.view_id].join('/') });
  }
  return { title: boards[0].title, screens };
}
module.exports = { acceptedDesign, acceptedDesigns, reviewDesign, retainedScreens };
