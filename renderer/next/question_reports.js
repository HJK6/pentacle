'use strict';

const { renderReport, updateComments } = require('../report_render');

// The report a report review card names, read from the daemon by its row (the publisher's session and
// the asset id) and opened beside the card in the dashboard seat, where Design opens for a design review.
// The report is drawn by the existing viewer in its from-a-card mode; comments go to the report's own
// comment store, and the card counts the unresolved ones on this publication.
function createQuestionReports({ cc, doc, seat, onChange }) {
  const rows = new Map();
  let owner = null;

  const keyOf = report => `${report.stream_id}/${report.asset_id}`;
  // The viewer's own key for this row, apart from the same report opened as a tab.
  const viewKey = entry => `card:${entry.key}`;
  const target = report => ({ stream_id: report.stream_id, asset_id: report.asset_id });

  function row(report) {
    const key = keyOf(report);
    let entry = rows.get(key);
    if (!entry) {
      entry = { key, report, asset: null, comments: [], unresolved: null, error: '', failed: '', failures: { report: '', comments: '' }, loading: null };
      rows.set(key, entry);
      void load(entry);
    }
    return entry;
  }

  // Each read keeps its own failure until that same read succeeds: reading the comments never clears a report
  // that could not be read, nor the reverse. `error` and `failed` are what the card shows, the report first.
  function mark(entry, kind, message) {
    entry.failures[kind] = message;
    entry.error = entry.failures.report || entry.failures.comments;
    entry.failed = entry.failures.report ? 'report' : entry.failures.comments ? 'comments' : '';
  }

  async function readComments(entry) {
    const reply = await cc.assetCommentsList?.(target(entry.report));
    if (!reply || reply.ok === false || !Array.isArray(reply.comments)) throw new Error(reply?.error || 'The comments could not be read.');
    entry.comments = reply.comments;
    entry.unresolved = reply.comments.filter(comment => !comment.resolved).length;
  }

  // A read asked for while one is running is not dropped: it runs once that one ends, so a comment or a
  // publication that arrives mid-read is counted.
  function load(entry, { asset = true } = {}) {
    if (entry.loading) {
      entry.again = { asset: !!(entry.again?.asset || asset) };
      return entry.loading;
    }
    entry.loading = (async () => {
      let reading = 'report';
      try {
        if (asset) {
          const reply = await cc.assetGet?.(target(entry.report));
          if (!reply || reply.ok === false || !reply.asset) throw new Error(reply?.error || 'The report could not be read.');
          entry.asset = reply.asset;
          mark(entry, 'report', '');
        }
        reading = 'comments';
        await readComments(entry);
        mark(entry, 'comments', '');
      } catch (error) {
        mark(entry, reading, error?.message || (reading === 'report' ? 'The report could not be read.' : 'The comments could not be read.'));
      } finally {
        entry.loading = null;
      }
      if (owner?.key === entry.key) { repaintOpen(entry, asset); retitle(); }
      onChange?.();
      const again = entry.again;
      entry.again = null;
      if (again) await load(entry, again);
    })();
    return entry.loading;
  }

  // A comment change leaves the reader where he was; the first read draws the report; a new publication redraws the report.
  function repaintOpen(entry, full) {
    if (!owner?.host?.isConnected) return;
    if (!full && owner.root?.isConnected && updateComments(viewKey(entry), entry.comments)) return;
    mountViewer(entry);
  }

  async function commentCall(entry, method, args) {
    const reply = await cc[method]?.({ ...target(entry.report), ...args });
    if (!reply || reply.ok === false) throw new Error(reply?.error || 'The comment could not be saved.');
    // The comment is saved; a recount that fails puts the card in the same failed-read state as any read.
    try {
      await readComments(entry);
      mark(entry, 'comments', '');
    } catch (error) {
      mark(entry, 'comments', error?.message || 'The comments could not be read.');
    }
    updateComments(viewKey(entry), entry.comments);
    onChange?.();
  }

  // The seat's head names the report's source and age, known once the report is read.
  function retitle() {
    if (owner && typeof owner.title === 'function') seat?.retitle?.(owner.key, owner.title());
  }

  function mountViewer(entry) {
    if (!owner || owner.key !== entry.key) return;
    const host = owner.host;
    if (!entry.asset) {
      host.replaceChildren();
      const line = doc.createElement('p');
      line.className = 'nq-report-state';
      line.textContent = entry.error || 'Opening the report…';
      host.appendChild(line);
      return;
    }
    const root = renderReport(doc, entry.asset.body, {
      classPrefix: 'slot-asset',
      asset: { ...entry.asset, asset_key: viewKey(entry) },
      comments: entry.comments,
      mode: 'card',
      composer: owner.composer,
      actions: {
        addComment: comment => commentCall(entry, 'assetCommentAdd', {
          section_id: comment.section_id, block_id: comment.block_id, run_index: comment.run_index,
          excerpt: comment.excerpt, body: comment.body,
        }),
        editComment: (commentId, body) => commentCall(entry, 'assetCommentEdit', { comment_id: commentId, body }),
        deleteComment: commentId => commentCall(entry, 'assetCommentDelete', { comment_id: commentId }),
      },
    });
    host.replaceChildren(root);
    owner.root = root;
  }

  return {
    keyOf,
    // { asset, unresolved, error, failed, loading } for the card; the first read starts on first use.
    info: report => row(report),
    // The card's Retry after a failed read: the report and its comments are read again.
    retry(report) {
      const entry = row(report);
      const reading = load(entry, { asset: true });
      onChange?.();
      return reading;
    },
    open(item, report, { title, composer } = {}) {
      const entry = row(report);
      const host = seat?.open?.(entry.key, (typeof title === 'function' ? title() : title) || '');
      if (!host) return;
      owner = { id: item.id, key: entry.key, host, composer, title, root: null };
      mountViewer(entry);
      void load(entry, { asset: !entry.asset || !!entry.failures.report });
    },
    showing: report => !!seat?.showing && seat.showing() === keyOf(report),
    // The report opened for a question closes with it, unless the seat has moved on to something else.
    release(onlyId) {
      if (!owner || (onlyId && owner.id !== onlyId)) return;
      const { key } = owner;
      owner = null;
      if (seat?.showing?.() === key) seat.close?.();
    },
    // The seat closed by itself (its close button, another dashboard).
    closed() { owner = null; },
    // asset.update and asset.removed frames: a comment made anywhere changes the count, a new
    // publication redraws the report.
    frame(frame) {
      if (frame?.type !== 'asset.update' && frame?.type !== 'asset.removed') return;
      const owner = frame.session_key?.stream_id || (frame.session_key ? `${frame.session_key.host}:${frame.session_key.session_name}` : '');
      const key = owner && frame.asset_id ? `${owner}/${frame.asset_id}` : null;
      const entry = key && rows.get(key);
      if (!entry) return;
      if (frame.type === 'asset.removed') { entry.asset = null; mark(entry, 'report', 'The report was deleted.'); onChange?.(); return; }
      const republished = entry.asset && frame.revision !== undefined && frame.revision !== entry.asset.revision;
      void load(entry, { asset: !entry.asset || republished || !!entry.failures.report });
    },
  };
}

module.exports = { createQuestionReports };
