'use strict';

const { icon, make } = require('./question_blocks');
const voice = require('./question_voice');
const { relativeTime } = require('./design_viewer');

// A report to review on its card (review, subkind report): the report as one tile that opens it beside
// the card, then Reject and Accept, or, once the publication has comments, one Submit feedback with
// their number. Reject asks why in a box on the card; the reason and every comment can be spoken, with
// the chat composer's recording panel, and are sent as said.
function mountReport(api, form, item, card, current) {
  const { doc } = api;
  const draft = current.draft;
  const report = card.report;
  const reports = api.reports;
  api.trackReport(item.id);

  // ---- the tile
  const tile = make(doc, 'button', 'nq-report-tile', form);
  tile.type = 'button';
  tile.dataset.testid = 'next-question-report';
  const tileIcon = make(doc, 'span', 'nq-report-icon', tile);
  tileIcon.appendChild(icon(doc, 'report', 16));
  const words = make(doc, 'span', 'nq-report-words', tile);
  make(doc, 'span', 'nq-report-title', words, report.title);
  const meta = make(doc, 'span', 'nq-report-meta', words, 'Report');
  const chip = make(doc, 'span', 'nq-report-chip', tile);
  tile.addEventListener('click', () => {
    reports.open(item, report, { title: () => api.reportTitle(item, reports.info(report)), composer: commentComposer });
    api.reportOpened(item);
  });

  // ---- a failed read: Reject and Accept stay disabled, and the card says so with a Retry that reads again
  const readError = make(doc, 'div', 'nq-report-error', form);
  readError.setAttribute('role', 'alert');
  readError.hidden = true;
  const readErrorText = make(doc, 'span', 'nq-feedback-error nq-report-error-text', readError);
  const retry = make(doc, 'button', 'next-question-retry nq-report-retry', readError, 'Retry');
  retry.type = 'button';
  retry.addEventListener('click', () => { void reports.retry(report); });

  // Reject and Accept (or Submit feedback) wait until the comments on this publication are counted, and
  // stay disabled while the report or its comments could not be read.
  const undecided = () => { const info = reports.info(report); return info.unresolved === null || !!info.error; };

  // ---- the reason box: draft.reject = { text, phase, error, levels, durationMs, seq } while open
  const isCurrent = rec => draft.reject === rec;
  const rejectHost = make(doc, 'div', 'nq-reject', null);
  rejectHost.hidden = true;
  make(doc, 'span', 'nq-label', rejectHost, 'Why you are rejecting it');
  const box = make(doc, 'div', 'nq-fb', rejectHost);
  const reason = make(doc, 'textarea', 'next-question-own nq-reject-text', box);
  reason.rows = 3;
  reason.placeholder = 'Say or type why';
  reason.setAttribute('aria-label', 'Why you are rejecting it');
  reason.addEventListener('input', () => { if (draft.reject) { draft.reject.text = reason.value; api.syncForms(item.id); } });
  let rejectPanel = null;
  if (api.dictation()?.supported()) {
    const mic = make(doc, 'button', 'nq-mic', box);
    mic.type = 'button';
    mic.setAttribute('aria-label', 'Speak');
    mic.appendChild(icon(doc, 'mic', 16));
    mic.addEventListener('click', () => {
      void voice.startRecording(api, item, draft.reject, { isCurrent, onTick: () => rejectPanel.paint(draft.reject) });
    });
    rejectPanel = voice.mountVoicePanel(doc, rejectHost, () => { if (draft.reject) void voice.dropRecording(api, item, draft.reject); });
  }
  const rejectError = make(doc, 'p', 'nq-feedback-error', rejectHost);
  rejectError.setAttribute('role', 'alert');
  const rejectFoot = make(doc, 'div', 'next-question-actions nq-footer nq-reject-foot', rejectHost);
  const rejectCancel = make(doc, 'button', 'next-question-skip nq-reject-cancel', rejectFoot, 'Cancel');
  rejectCancel.type = 'button';
  rejectCancel.addEventListener('click', () => { void cancelReject(); });
  const rejectSend = make(doc, 'button', 'next-question-send nq-danger nq-reject-send', rejectFoot, 'Reject');
  rejectSend.type = 'button';
  rejectSend.addEventListener('click', () => {
    const rec = draft.reject;
    if (!rec || undecided()) return;
    if (rec.phase === 'recording') { void rejectSpoken(rec); return; }
    if (voice.live(rec)) return;
    const prepared = reportAnswer('reject', rec.text);
    if (prepared) void api.send(item, false, prepared);
  });

  function openReject() {
    if (undecided()) return;
    draft.reject = { text: '', phase: 'idle', error: '', levels: [], durationMs: 0, seq: 0 };
    api.syncForms(item.id);
    reason.focus?.();
  }

  async function cancelReject() {
    const rec = draft.reject;
    const recording = voice.live(rec);
    if (rec) { rec.seq += 1; voice.stopTicks(api, rec); }
    draft.reject = null;
    if (!recording) { api.syncForms(item.id); return; }
    api.releaseDictation(item.id);
    api.syncForms(item.id);
    await api.dictation()?.cancel();
  }

  async function rejectSpoken(rec) {
    const said = await voice.finishRecording(api, item, rec, isCurrent);
    if (!said) return;
    rec.text = [rec.text.trim(), said].filter(Boolean).join('\n');
    // The count may have failed while it was transcribed: keep what was said and send nothing.
    if (undecided()) { api.syncForms(item.id); return; }
    const prepared = reportAnswer('reject', rec.text);
    if (prepared) await api.send(item, false, prepared);
    else api.syncForms(item.id);
  }

  // ---- the comment box in the report: the viewer's field and send, plus a microphone
  // draft.comment = { phase, error, levels, durationMs, seq } while a comment is being recorded
  let commentUi = null;
  const isComment = rec => draft.comment === rec;
  function commentComposer(compose, boxApi) {
    const mic = doc.createElement('button');
    mic.type = 'button';
    mic.className = 'slot-asset-report-icon-btn nq-report-mic';
    mic.setAttribute('aria-label', 'Speak');
    mic.title = 'Speak';
    mic.appendChild(icon(doc, 'mic', 15));
    compose.insertBefore(mic, boxApi.submit);
    if (!api.dictation()?.supported()) mic.hidden = true;
    const panelUi = voice.mountVoicePanel(doc, compose, () => { if (draft.comment) void voice.dropRecording(api, item, draft.comment); });
    compose.insertBefore(panelUi.panel, boxApi.submit);
    const error = doc.createElement('p');
    error.className = 'nq-feedback-error nq-report-comment-error';
    error.setAttribute('role', 'alert');
    compose.after(error);
    mic.addEventListener('click', () => {
      draft.comment = { phase: 'idle', error: '', levels: [], durationMs: 0, seq: 0 };
      void voice.startRecording(api, item, draft.comment, { isCurrent: isComment, onTick: () => commentUi?.paint() });
    });
    // Send while recording: the typed text and what was said become the comment, without showing the
    // words first.
    function submit() {
      const rec = draft.comment;
      if (!voice.live(rec)) return false;
      if (rec.phase !== 'recording') return true;
      const typed = boxApi.field.value.trim();
      void (async () => {
        const said = await voice.finishRecording(api, item, rec, isComment);
        if (!said) return;
        draft.comment = null;
        await boxApi.send([typed, said].filter(Boolean).join('\n'));
      })();
      return true;
    }
    commentUi = {
      paint() {
        const rec = draft.comment;
        const recording = voice.live(rec);
        boxApi.field.hidden = recording;
        mic.hidden = recording || !api.dictation()?.supported();
        panelUi.paint(rec);
        compose.classList.toggle('is-recording', recording);
        error.hidden = !rec?.error;
        error.textContent = rec?.error || '';
      },
    };
    commentUi.paint();
    // The box shut (Escape, a press elsewhere, a comment sent) or moved to another part: a recording
    // made for this part is thrown away, never carried to the next one.
    function close() {
      const rec = draft.comment;
      draft.comment = null;
      if (voice.live(rec)) void voice.dropRecording(api, item, rec);
    }
    return { submit, close };
  }

  function reportAnswer(choice, text) {
    if (choice === 'accept') return { payload: { selections: ['accept'], submit: true }, label: report.title, receiptLabel: 'Accepted', hasNote: false };
    if (choice === 'reject') {
      const why = String(text || '').trim();
      return why ? { payload: { selections: ['reject'], custom_text: why, submit: true }, label: why, receiptLabel: 'Rejected', hasNote: false } : null;
    }
    const count = reports.info(report).unresolved || 0;
    const words = `${count} comment${count === 1 ? '' : 's'}`;
    return { payload: { selections: ['feedback'], custom_text: words, submit: true }, label: `${words} on the report`, receiptLabel: 'Feedback sent', hasNote: false };
  }

  return {
    mountReject(parent) { parent.appendChild(rejectHost); },
    // The footer's buttons: Reject and Accept, or Submit feedback with the count while there are comments.
    footer(button) {
      const count = reports.info(report).unresolved || 0;
      const decide = choice => { if (!undecided()) void api.send(item, false, reportAnswer(choice)); };
      if (count > 0) {
        const send = button('', 'next-question-send nq-primary nq-report-feedback', () => decide('feedback'));
        send.append(make(doc, 'span', '', null, 'Submit feedback'), make(doc, 'span', 'nq-count', null, String(count)));
        return send;
      }
      button('Reject', 'nq-secondary nq-report-reject', openReject);
      const accept = button('', 'next-question-send nq-primary nq-approve nq-report-accept', () => decide('accept'));
      accept.append(icon(doc, 'ok', 14, 2.6), make(doc, 'span', 'nq-approve-label', null, 'Accept'));
      return accept;
    },
    footerKey: () => {
      const info = reports.info(report);
      const count = info.unresolved || 0;
      return count > 0 ? `feedback:${count}` : info.unresolved === null && !info.error ? 'counting' : 'decide';
    },
    undecided,
    rejectOpen: () => !!draft.reject,
    paint() {
      const info = reports.info(report);
      // A comment made while the reason box is open turns the answer into Submit feedback: the box closes.
      if ((info.unresolved || 0) > 0 && draft.reject) { void cancelReject(); return; }
      const age = info.asset?.updated_at ? relativeTime(info.asset.updated_at, Date.now()) : '';
      meta.textContent = age ? `Report · ${age}` : 'Report';
      const open = reports.showing(report);
      chip.replaceChildren(icon(doc, 'expand', 12), open ? 'Open beside' : 'Open report');
      tile.classList.toggle('is-open', open);
      tile.setAttribute('aria-label', `${report.title}, ${open ? 'open beside' : 'open report'}`);
      readError.hidden = !info.error;
      readErrorText.textContent = info.failed === 'comments' ? 'The comments on the report could not be read.' : 'The report could not be read.';
      retry.dataset.paintDisabled = String(!!info.loading);
      const rec = draft.reject;
      rejectHost.hidden = !rec;
      if (rec) {
        const recording = voice.live(rec);
        if (reason.value !== rec.text) reason.value = rec.text;
        box.hidden = recording;
        rejectPanel?.paint(rec);
        rejectError.hidden = !rec.error;
        rejectError.textContent = rec.error || '';
        rejectSend.dataset.paintDisabled = String(undecided() || (rec.phase === 'recording' ? false : recording || !rec.text.trim()));
      }
      commentUi?.paint();
    },
  };
}

module.exports = { mountReport };
