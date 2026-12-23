'use strict';

const { icon, make } = require('./question_blocks');
const model = require('./question_card_model');
const voice = require('./question_voice');

// A design review answered where it is read: the bar under its set in Design. It offers what the review's
// Questions card offers, the approval or feedback typed or spoken, through the card's own send, with the
// question's one draft, so the card beside it shows the same words. After a send it shows its own receipt
// for the card's receipt time, then calls `done`. Later stays on the card. What it shows and what it sends are
// drawn from the latest facts each time, and nothing read earlier is kept: the question as the page now has it
// (`latest`, the mounted one once it has left the list), its source (`source`) and the board's date in the
// latest listing (`changedAt`).
const BUSY = { sending: 'Sending answer…', checking: 'Checking answer status…' };

function mountAnswerBar(api, host, item, { source = () => '', origin = 'address', changedAt, approvalReady = () => true, latest = () => item, openQuestion, done } = {}) {
  const { doc } = api;
  // The approval is the question's first option, as the card offers it.
  const approval = () => model.rawOptions(latest().shown)[0];
  const state = () => api.stateFor(item.id);
  const draftOf = () => state().draft;
  let writing = false, sent = '', finished = false, focusNext = false, recording = null;

  const bar = make(doc, 'div', 'design-answer-bar', host);
  bar.dataset.questionId = item.id;

  // ---- at rest: who asks, Give feedback and the approval
  const rest = make(doc, 'div', 'design-answer-rest', bar);
  const who = make(doc, 'div', 'design-answer-who', rest);
  make(doc, 'i', 'design-asks', who).setAttribute('aria-hidden', 'true');
  const line = make(doc, 'span', 'design-answer-line', who);
  const notSent = make(doc, 'span', 'design-answer-not-sent', who, 'Not sent');
  make(doc, 'span', 'design-answer-space', rest);
  const giveFeedback = button(rest, 'Give feedback', 'design-answer-button', () => startWriting());
  // The approval is checked against the facts at the click: a board that has changed since the question was
  // asked refuses it, and the bar shows Open question instead; a feedback draft stays as it is.
  const approve = button(rest, '', 'design-answer-button is-primary design-answer-approve', () => {
    if (!approvalReady() || boardChanged()) { paint(); return; }
    const shown = latest().shown;
    answer('approved', model.optionAnswer(shown, model.rawOptions(shown)[0].value));
  });
  approve.append(icon(doc, 'ok', 14, 2.6));
  const approveLabel = make(doc, 'span', '', approve);
  const reopen = button(rest, 'Open question', 'design-answer-button is-primary design-answer-open', () => openQuestion?.());

  // ---- feedback: the box, the mic, Cancel and Send feedback
  const write = make(doc, 'div', 'design-answer-write', bar);
  const field = make(doc, 'div', 'design-answer-field', write);
  const box = make(doc, 'textarea', 'design-answer-text', field);
  box.rows = 3;
  box.placeholder = 'Say or type what to change';
  box.setAttribute('aria-label', 'Your feedback');
  box.addEventListener('input', () => {
    feedback().text = box.value;
    api.syncForms(item.id);
  });
  // Escape in the box brings the bar back and keeps what was typed; it does nothing else.
  box.addEventListener('keydown', event => {
    if (event.key !== 'Escape') return;
    event.preventDefault();
    event.stopPropagation();
    writing = false;
    paint();
  });
  const dictation = api.dictation();
  const mic = dictation?.supported() ? button(field, '', 'design-answer-mic', () => {
    const rec = recording = feedback();
    void voice.startRecording(api, item, rec, { isCurrent: same => draftOf().feedback === same, onTick: () => panel.paint(draftOf().feedback) });
  }) : null;
  mic?.setAttribute('aria-label', 'Speak');
  mic?.appendChild(icon(doc, 'mic', 16));
  const panel = voice.mountVoicePanel(doc, write, () => { const rec = draftOf().feedback; if (rec) void voice.dropRecording(api, item, rec); });
  const error = make(doc, 'p', 'design-answer-error', write);
  error.setAttribute('role', 'alert');
  const foot = make(doc, 'div', 'design-answer-foot', write);
  make(doc, 'span', 'design-answer-space', foot);
  button(foot, 'Cancel', 'design-answer-button', () => {
    const rec = draftOf().feedback;
    if (voice.live(rec)) void voice.dropRecording(api, item, rec);
    writing = false;
    paint();
  });
  const sendFeedback = button(foot, 'Send feedback', 'design-answer-button is-primary design-answer-send', () => {
    const rec = draftOf().feedback;
    if (!rec) return;
    if (rec.phase === 'recording') { void sendSpoken(rec); return; }
    if (voice.live(rec)) return;
    const prepared = model.feedbackAnswer(rec.text);
    if (prepared) answer('feedback', prepared);
  });

  // ---- what follows a send: sending, checking, the receipt
  const status = make(doc, 'div', 'design-answer-status', bar);
  const statusText = make(doc, 'span', '', status);
  const check = button(status, 'Check answer status', 'design-answer-button', () => { void api.reconcile(latest()); });
  const receipt = make(doc, 'div', 'design-answer-receipt', bar);
  receipt.setAttribute('role', 'status');
  receipt.appendChild(icon(doc, 'ok', 17, 2.2));
  const receiptWord = make(doc, 'b', '', receipt);
  const receiptTold = make(doc, 'span', '', receipt);

  function button(parent, text, className, activate) {
    const control = make(doc, 'button', className, parent, text);
    control.type = 'button';
    control.addEventListener('click', activate);
    return control;
  }

  // The question's one feedback draft, as the card's Give feedback starts it.
  function feedback() {
    const draft = draftOf();
    if (!draft.feedback) {
      draft.feedback = { text: '', phase: 'idle', error: '', levels: [], durationMs: 0, seq: 0 };
      draft.feedbackSeq += 1;
    }
    return draft.feedback;
  }

  function startWriting() {
    feedback();
    writing = true;
    focusNext = true;
    api.syncForms(item.id);
    paint();
  }

  function answer(kind, prepared) {
    if (!prepared) return;
    sent = kind;
    state().answeredIn = origin === 'card' ? 'design-card' : 'design';
    void api.send(latest(), false, prepared);
  }

  // Send feedback while recording: stop, turn it into text, and answer with the typed text and the words.
  async function sendSpoken(rec) {
    const words = await voice.finishRecording(api, item, rec, same => draftOf().feedback === same);
    if (!words) return;
    rec.text = [rec.text.trim(), words].filter(Boolean).join('\n');
    const prepared = model.feedbackAnswer(rec.text);
    if (prepared) answer('feedback', prepared);
    else api.syncForms(item.id);
  }

  // The review was asked before the board last changed: the board's date in the listing is later than the
  // question's. With either time unknown, the card's own flag says so.
  function boardChanged() {
    const now = latest();
    const board = Date.parse(changedAt?.() || ''), asked = Date.parse(now.notification?.created_at || '');
    if (Number.isFinite(board) && Number.isFinite(asked)) return board > asked;
    return now.card?.design?.current === false;
  }

  function paint() {
    const current = state();
    const phase = current.phase;
    // A send that did not go through gives the bar back; a retry from the card is the card's own.
    if (phase === 'open' || phase === 'not_sent') { sent = ''; if (current.answeredIn) current.answeredIn = ''; }
    const shows = !!sent && phase === 'sent' && current.receiptExpiresAt > Date.now();
    if (sent && !finished && !shows && ['sent', 'answered', 'closed'].includes(phase)) {
      finished = true;
      done?.();
      return;
    }
    const busy = !!BUSY[phase] || phase === 'check_failed';
    const rec = draftOf().feedback;
    const view = shows ? 'receipt' : busy ? 'status' : writing ? 'write' : 'rest';
    bar.dataset.view = view;
    // Not sent shows where the answer was given: beside the approval, or in the feedback box's foot.
    if (view === 'write') foot.prepend(notSent);
    else who.append(notSent);
    rest.hidden = view !== 'rest';
    write.hidden = view !== 'write';
    status.hidden = view !== 'status';
    receipt.hidden = view !== 'receipt';
    receiptWord.textContent = sent === 'feedback' ? 'Feedback sent' : 'Approved';
    statusText.textContent = BUSY[phase] || current.retryMessage || 'Answer status could not be checked.';
    check.hidden = phase !== 'check_failed';
    notSent.hidden = phase !== 'not_sent';
    const changed = boardChanged();
    bar.classList.toggle('is-changed', changed);
    line.replaceChildren();
    if (changed) line.textContent = 'This board changed after the review was asked.';
    else {
      const label = latest().card?.design?.label ?? item.card.design.label;
      const asker = source();
      if (asker) { make(doc, 'b', '', line, asker); line.append(` asks · ${label}`); }
      else line.textContent = `Review · ${label}`;
    }
    approveLabel.textContent = approve.title = approval().label;
    receiptTold.textContent = source() ? `${source()} has been told.` : '';
    receiptTold.hidden = !source();
    approve.hidden = changed;
    approve.disabled = !approvalReady();
    reopen.hidden = !changed;
    const recording = voice.live(rec);
    if (box.value !== (rec?.text ?? '')) box.value = rec?.text ?? '';
    box.parentElement.hidden = recording;
    panel.paint(rec);
    error.hidden = !rec?.error;
    error.textContent = rec?.error || '';
    sendFeedback.disabled = rec?.phase === 'recording' ? false : recording || !rec?.text.trim();
    if (focusNext && view === 'write') { focusNext = false; box.focus?.({ preventScroll: true }); }
  }

  return {
    id: item.id,
    paint,
    // Its own answer on its way or its receipt showing: the bar keeps its question until `done`.
    holding: () => !!sent && !finished && !['open', 'not_sent'].includes(state().phase),
    // The bar leaves with its set: a recording it started is cancelled, and the typed words stay in the draft.
    destroy() {
      const rec = draftOf().feedback;
      if (rec && rec === recording && voice.live(rec)) void voice.dropRecording(api, item, rec);
      bar.remove();
    },
  };
}

module.exports = { mountAnswerBar };
