'use strict';

const PREFIX = /^\/next\/(embed\/)?design(?=\/|$)/;
// Project, design and view IDs use the Design library's ID grammar.
const ID = /^[a-z0-9][a-z0-9-]{0,79}$/;
const REVISION = /^[0-9a-f]{64}$/;
// A set names up to twelve screens of the board, as a design review does.
const SET_LIMIT = 12;

// `set=a,b,c`: 1 to 12 distinct ids separated by plain commas, or null when the value breaks that rule.
function parseSet(value) {
  const ids = value.split(',');
  if (ids.length > SET_LIMIT || ids.some(id => !ID.test(id)) || new Set(ids).size !== ids.length) return null;
  return ids;
}

function parseDesignRoute(raw) {
  if (typeof raw !== 'string' || raw.includes('#')) return null;
  const at = raw.indexOf('?');
  const pathname = at < 0 ? raw : raw.slice(0, at);
  const query = at < 0 ? null : raw.slice(at + 1);
  const prefix = PREFIX.exec(pathname);
  if (!prefix) return null;

  const mode = prefix[1] ? 'embed' : 'workspace';
  const suffix = pathname.slice(prefix[0].length);
  if (!suffix) return query === null ? { mode, target: null } : null;

  const ids = suffix.slice(1).split('/');
  if (ids.length < 2 || ids.length > 3 || ids.some(id => !ID.test(id))) return null;
  const [project_id, design_id, view_id] = ids;
  const target = { project_id, design_id };
  if (view_id !== undefined) target.view_id = view_id;
  let setQuery = query;
  if (query?.startsWith('rev=')) {
    const [revision, set, ...extra] = query.split('&');
    if (!REVISION.test(revision.slice(4)) || extra.length || (set !== undefined && !/^set(=|$)/.test(set))) return null;
    target.revision_id = revision.slice(4);
    setQuery = set ?? null;
  }
  if (setQuery !== null && (!/^set(=|$)/.test(setQuery) || setQuery.includes('&'))) return null;
  // A set that breaks its rule is dropped and the path is read as it is.
  const set = setQuery === null ? null : parseSet(setQuery.slice('set='.length));
  if (set) target.view_ids = set;
  return { mode, target };
}

module.exports = { parseDesignRoute, SET_LIMIT };
