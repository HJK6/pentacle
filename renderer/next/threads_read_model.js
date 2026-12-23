'use strict';

// The shared decoder is the sole interpretation of the frozen v1 wire. This
// view adapter keeps the original subject and destination metadata intact.
const {
  decodeThreadList, decodeThreadShow, decodeThreadTimeline, decodeAssistantHomeHistory, decodeThreadTimelineKey,
  hasThreadAppendTarget, threadEntryBody, threadEntryPresentation,
} = require('../../pentacle-chat-core/src/services/threadTimeline.ts');
const { groupThreadsByLane } = require('../../pentacle-chat-core/src/services/threadLaneGroups.ts');
const { threadListStatusFacts, threadDetailStatusFacts } = require('../../pentacle-chat-core/src/services/threadStatusFacts.ts');
const { parseDashboardLinkEvent } = require('../../pentacle-chat-core/src/services/dashboardLinks.ts');

function lanePresentation(filing, group) {
  if (!filing) return { lane: 'Lane unavailable', laneState: 'unknown', homeLaneId: null };
  const id = filing.home_lane;
  if (id === null) return { lane: 'No lane', laneState: 'none', homeLaneId: null };
  if (!group.title) {
    return { lane: 'Lane unavailable', laneState: 'unknown', homeLaneId: id };
  }
  return { lane: group.title, laneState: 'known', homeLaneId: id };
}

function currentInventory(inventory, inventoryCurrent) {
  return inventoryCurrent && Array.isArray(inventory?.lanes) ? inventory : undefined;
}

function readThreadList(reply, { inventory, inventoryCurrent = false } = {}) {
  const list = decodeThreadList(reply);
  if (!list) throw new TypeError('Invalid thread list response');
  const groups = groupThreadsByLane(list.threads, currentInventory(inventory, inventoryCurrent));
  const byRow = new Map(groups.flatMap(group => group.rows.map(row => [row, group])));
  return list.threads.map(row => {
    const facts = threadListStatusFacts(row);
    const group = byRow.get(row);
    const updatedAt = facts.lastVisibleAt === null ? NaN : Date.parse(facts.lastVisibleAt);
    return {
      id: row.thread_id, title: row.title, threadState: row.state,
      canonicalThreadId: row.canonical_thread_id, mergedInto: row.merged_into,
      laneGroupKey: group.key, ...lanePresentation(row.filing, group), hue: row.filing?.color_key || 'neutral',
      lastVisibleAt: facts.lastVisibleAt, waiting: facts.waiting,
      state: facts.waiting === true ? 'ask' : '', listFacts: facts,
      updatedAt: Number.isFinite(updatedAt) ? updatedAt : null,
    };
  });
}

function readTimelinePage(reply) {
  return presentTimelinePage(decodeThreadTimeline(reply), true);
}

function readAssistantHistoryPage(reply, sourceId, streamId, anchorKey) {
  return presentTimelinePage(decodeAssistantHomeHistory(reply, sourceId, streamId, anchorKey));
}

function presentTimelinePage(page, threadMedia = false) {
  if (!page) throw new TypeError('Invalid thread timeline response or cursor');
  return {
    entries: page.entries.map(row => {
      const body = threadEntryBody(row), presentation = threadEntryPresentation(row);
      const dashboardLink = presentation === 'reply' && body.full && !body.sourceMissing
        ? parseDashboardLinkEvent({ raw: { dashboard_link: row.dashboard_link } }) : null;
      return {
        identity: [row.subject_kind, row.subject_stream, row.subject_id],
        kind: presentation === 'activity' ? 'event' : presentation,
        ...(threadMedia && presentation === 'input' && body.full && !body.sourceMissing && {
          ...(row.attachments && { attachments: row.attachments }), ...(row.voice && { voice: row.voice }),
        }),
        ...(dashboardLink && { dashboardLink, attachments: Array.isArray(row.attachments)
          ? row.attachments.filter(item => item?.mime === 'image/png' && /^[0-9a-f]{64}$/.test(item.key)) : undefined }),
        text: body.text, fullText: body.full, preview: presentation !== 'activity' && !body.full,
        sourceMissing: body.sourceMissing, happenedAt: row.happened_at, detail: row.detail,
        author: row.author, pointer: row.pointer, requestId: row.request_id,
        subjectKind: row.subject_kind, subjectStream: row.subject_stream, subjectId: row.subject_id,
      };
    }),
    nextKey: page.next_key && page.next_key.slice(),
  };
}

function readThreadContext(reply, threadId, { fresh = false, inventory, inventoryCurrent = false,
  factsFresh = false, currentListRow } = {}) {
  const show = decodeThreadShow(reply, threadId);
  if (!show) throw new TypeError('Invalid thread show response');
  const allowed = hasThreadAppendTarget(show, threadId, fresh);
  const [group] = groupThreadsByLane([show], currentInventory(inventory, inventoryCurrent));
  return {
    threadId: show.thread_id, title: show.title, threadState: show.state,
    canonicalThreadId: show.canonical_thread_id, mergedInto: show.merged_into,
    ...lanePresentation(show.filing, group), hue: show.filing?.color_key || 'neutral',
    detailFacts: threadDetailStatusFacts(currentListRow, show, factsFresh),
    appendProtocol: show.append_protocol,
    appendTarget: allowed && show.append_target
      ? { stream_id: show.append_target.stream_id, generation: show.append_target.generation } : null,
  };
}

module.exports = { readThreadList, readTimelinePage, readThreadContext, readAssistantHistoryPage, decodeThreadTimelineKey };
