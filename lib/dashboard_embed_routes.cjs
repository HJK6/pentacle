'use strict';

// The app's page for one catalog board, read exactly as the shared core's
// buildDashboardEmbedPath writes it (pentacle-chat-core/src/services/dashboardLinks.ts):
// /next/embed/dashboard/<id>[/<segment>]{0,3}. Encoded, empty or extra segments,
// trailing slashes, queries, fragments and Design are unreadable.

const PAGE_PREFIX = '/next/embed/dashboard/';
const BOARD_ID = /^[a-z0-9][a-z0-9-]{1,63}$/;
const SEGMENT = /^[a-z0-9][a-z0-9-]{0,79}$/;
const MAX_SEGMENTS = 3;

const isBoardId = value => typeof value === 'string' && value !== 'design' && BOARD_ID.test(value);

function parseDashboardEmbedRoute(url) {
  if (typeof url !== 'string' || !url.startsWith(PAGE_PREFIX) || /[?#]/.test(url)) return null;
  const [dashboard, ...segments] = url.slice(PAGE_PREFIX.length).split('/');
  if (!isBoardId(dashboard)) return null;
  if (!segments.length) return { dashboard };
  if (segments.length > MAX_SEGMENTS || !segments.every(segment => SEGMENT.test(segment))) return null;
  return { dashboard, target: { path: segments } };
}

module.exports = { PAGE_PREFIX, isBoardId, parseDashboardEmbedRoute };
