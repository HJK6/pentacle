'use strict';

const { createReportReview } = require('./report_review');
const { renderReport, updateComments } = require('../report_render');

// The report a report review card names, read from the daemon by its row (the publisher's session and
// the asset id) and opened beside the card in the dashboard seat, where Design opens for a design review.
// Version 1 counts comments separately. Version 2 reads the body and review together.
function createQuestionReports({ cc, doc, seat, buildId, onChange }) {
  const rows = new Map();
  let owner = null;

  const keyOf = report => `${report.stream_id}/${report.asset_id}`;
  // The viewer's own key for this row, apart from the same report opened as a tab.
  const viewKey = entry => `card:${entry.key}`;
  const target = report => ({ stream_id: report.stream_id, asset_id: report.asset_id });

  const publicationKey = report => JSON.stringify([keyOf(report), report.revision]);

  function row(report) {
    const key = keyOf(report);
    const publication = publicationKey(report);
    let entry = rows.get(publication);
    if (!entry) {
      entry = { key, report, asset: null, comments: [], unresolved: null, error: '', failed: '', failures: { report: '', review: '', comments: '' }, loading: null };
      rows.set(publication, entry);
      void load(entry);
    }
    return entry;
  }

  // Each read keeps its own failure until that same read succeeds: reading the comments never clears a report
  // that could not be read, nor the reverse. `error` and `failed` are what the card shows, the report first.
  function mark(entry, kind, message) {
    entry.failures[kind] = message;
    entry.error = entry.failures.report || entry.failures.review || entry.failures.comments;
    entry.failed = entry.failures.report ? 'report' : entry.failures.review ? 'review' : entry.failures.comments ? 'comments' : '';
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
    if (entry.v2) asset = true;
    if (entry.loading) {
      entry.again = { asset: !!(entry.again?.asset || asset) };
      return entry.loading;
    }
    entry.loading = (async () => {
      let reading = 'report';
      try {
        if (asset) {
          const reply = await cc.assetGet?.({ ...target(entry.report), report_schema: 2, client_name: 'web', client_build: buildId });
          if (!reply || reply.ok === false || !reply.asset) throw new Error(reply?.error || 'The report could not be read.');
          const body = typeof reply.asset.body === 'string' ? JSON.parse(reply.asset.body) : reply.asset.body;
          if (![1, 2].includes(body?.schema_version)) throw Error('Unsupported report format.');
          entry.asset = { ...reply.asset, body };
          entry.v2 = body.schema_version === 2;
          mark(entry, 'report', '');
          if (entry.v2) {
            reading = 'review';
            const review = reply.review;
            entry.review = null;
            if (review?.revision !== entry.asset.revision || !Array.isArray(review?.asked) ||
                !Array.isArray(review.accepts) || !Array.isArray(review.comments) ||
                ![review.left, review.unsent?.accepts, review.unsent?.entries].every(Number.isInteger)) {
              throw Error('The review could not be read.');
            }
            entry.review = review;
            mark(entry, 'comments', '');
            mark(entry, 'review', '');
          }
        }
        if (!entry.v2) {
          reading = 'comments';
          await readComments(entry);
          mark(entry, 'comments', '');
        }
      } catch (error) {
        mark(entry, reading, error?.message || (reading === 'report' ? 'The report could not be read.' : 'The comments could not be read.'));
      } finally {
        entry.loading = null;
      }
      if (owner?.entry === entry) { repaintOpen(entry, asset); retitle(); }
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
    if (owner.viewer && entry.review && owner.viewer.revision === entry.asset?.revision) {
      owner.viewer.update(entry.review, readOnly(entry));
      return;
    }
    if (!full && owner.root?.isConnected && updateComments(viewKey(entry), entry.comments)) return;
    mountViewer(entry);
  }

  function readOnly(entry) {
    return entry.closed || !!entry.error || !entry.review || entry.asset?.revision !== entry.report.revision;
  }

  // Keep rapid presses on different sections in order. A queued operation never
  // migrates to a replacement publication, even if recording or a read was slow.
  function write(entry, method, args) {
    const previous = entry.writing || Promise.resolve();
    const pending = previous.then(async () => {
      if (readOnly(entry)) return;
      entry.writeError = '';
      let result;
      try {
        for (const fields of Array.isArray(args) ? args : [args]) {
          if (readOnly(entry)) break;
          result = await cc[method]({ ...target(entry.report), expected_revision: entry.report.revision, ...fields });
          if (!result?.ok) throw Error(result?.error_code || result?.error || 'The review could not be saved.');
        }
      } catch (error) {
        entry.writeError = error.message;
        result = null;
      }
      if (result && method !== 'assetReviewSubmit') entry.submit = null;
      if (!entry.closed && (!result?.outcome || result.outcome === 'partial')) await load(entry);
      return result;
    }).finally(() => {
      if (entry.writing === pending) entry.writing = null;
      onChange();
    });
    entry.writing = pending;
    onChange();
    return pending;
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
    if (owner?.entry !== entry) return;
    const host = owner.host;
    owner.viewer?.dispose();
    owner.viewer = null;
    if (!entry.asset || (entry.v2 && !entry.review)) {
      host.replaceChildren();
      const line = doc.createElement('p');
      line.className = 'nq-report-state';
      line.textContent = entry.error || 'Opening the report…';
      host.appendChild(line);
      return;
    }
    if (entry.v2) {
      owner.viewer = createReportReview({
        doc, host, asset: entry.asset, author: entry.report.stream_id, composer: owner.composer,
        write: (method, args) => write(entry, method, args),
      });
      owner.viewer.update(entry.review, readOnly(entry));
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
    info: row,
    forget(report) {
      const key = publicationKey(report);
      const entry = rows.get(key);
      if (entry) entry.closed = true;
      rows.delete(key);
    },
    async submit(report, questionId) {
      const entry = row(report);
      if (readOnly(entry) || entry.writing) return;
      // Preserve the identity of a Submit across a lost response and reconnect.
      if (entry.submit?.question_id !== questionId) {
        entry.submit = { question_id: questionId, submit_id: doc.defaultView.crypto.randomUUID() };
      }
      const result = await write(entry, 'assetReviewSubmit', entry.submit);
      if (result) {
        entry.submit = null;
        if (result.outcome === 'partial') entry.receipt = result;
        onChange();
      }
      return result;
    },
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
      owner?.viewer?.dispose();
      owner = { entry, id: item.id, key: entry.key, host, composer, title, root: null };
      mountViewer(entry);
      void load(entry, { asset: !entry.asset || !!entry.failures.report });
    },
    showing: report => !!seat?.showing && seat.showing() === keyOf(report),
    // The report opened for a question closes with it, unless the seat has moved on to something else.
    release(onlyId) {
      if (!owner || (onlyId && owner.id !== onlyId)) return;
      const { key } = owner;
      owner.viewer?.dispose();
      owner = null;
      if (seat?.showing?.() === key) seat.close?.();
    },
    // The seat closed by itself (its close button, another dashboard).
    closed() { owner?.viewer?.dispose(); owner = null; },
    // asset.update and asset.removed frames: a comment made anywhere changes the count, a new
    // publication redraws the report.
    frame(frame) {
      if (frame?.type === '__reconnect' || frame?.connected === true) {
        for (const entry of rows.values()) if (entry.v2 || !entry.asset) void load(entry);
        return;
      }
      if (frame?.type !== 'asset.update' && frame?.type !== 'asset.removed') return;
      const owner = frame.session_key?.stream_id || (frame.session_key ? `${frame.session_key.host}:${frame.session_key.session_name}` : '');
      const key = owner && frame.asset_id ? `${owner}/${frame.asset_id}` : null;
      for (const entry of rows.values()) {
        if (entry.key !== key) continue;
        if (frame.type === 'asset.removed') {
          entry.asset = null;
          mark(entry, 'report', 'The report was deleted.');
          mountViewer(entry);
          onChange();
          continue;
        }
        const republished = frame.revision !== undefined && frame.revision !== entry.asset?.revision;
        void load(entry, { asset: !entry.asset || republished || !!entry.failures.report });
      }
    },
  };
}

module.exports = { createQuestionReports };
