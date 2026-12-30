import type { PentacleInterpretedEvent } from './pentacleEventInterpreter';
import { isSystemEndOfTurnEvent } from './pentacleStreamReducer';

// The service's private notices to the lead of a thread. The notice itself is never shown.
const PRIVATE_NOTICE = /^(?:thread_status_reminder:|plus-lane-|plus-title-|home-question:)/;
const NOTICE_MARKER = /^\[pentacle-notice:([^\]\s]+)\]/;
// With these words alone the lead says that the user needs nothing from this turn.
const NOTHING_FOR_USER = /^(?:nothing new|that was the complete result|next update in \d{1,5} minutes?)$/;
// A note between two steps is hidden only when it is clearly about the thread's record. In doubt, and in every other
// language, it is shown: a hidden request is far worse than a visible note.
const RECORD_KEEPING = /\bledger\b|\bclassif|\b(?:change|update|json) format\b|\bclosing list\b|\bobjective\b|\blanes?\b|\bidentity fields\b|\bthread(?:['\u2019]s)? (?:current )?(?:state|status|record)\b/i;
const MAY_NEED_USER = new RegExp([
  '[?\\uFF1F\\u061F]', 'https?://', '\\]\\(', '\\bplease\\b', '\\byou(?:r|\'ll|\\u2019ll)?\\b', '\\bapprov', '\\bconfirm', '\\bdeci[ds]',
  '\\bchoos', '\\bpermission', '\\bsign in\\b', '\\blog ?in\\b', '\\blet me know\\b', '\\boperator\\b', '\\buser\\b',
].join('|'), 'i');

function noticeId(item: PentacleInterpretedEvent) {
  const envelope = item.event.message_envelope as { kind?: unknown; id?: unknown } | undefined;
  if (envelope?.kind === 'notice_marker') return String(envelope.id ?? '');
  return NOTICE_MARKER.exec(String(item.event.text || ''))?.[1] ?? '';
}

function recordKeeping(text: string) {
  return text.length <= 200 && RECORD_KEEPING.test(text) && !MAY_NEED_USER.test(text);
}

function nothingForUser(text: string) {
  return NOTHING_FOR_USER.test(text.replace(/[*_`>"“”]/g, '').split(/\s+/).join(' ').trim().replace(/[.!]+$/, '').toLowerCase());
}

// An agent's own timer or helper has ended. Claude puts this into the transcript itself.
function ownWake(item: PentacleInterpretedEvent) {
  return item.event.raw?.subtype === 'synthetic-user' && String(item.event.text || '').trimStart().startsWith('<task-notification>');
}

/**
 * The rows that a lead wrote only while it worked on a private notice: its last words when they say that the user needs
 * nothing, and its notes on the thread's record before them. While it still works on a notice, those notes do not appear
 * either. A turn that its own timer or helper began is hidden only by the last words. Everything else stays, as do cards,
 * files and links, and every row of a turn whose start is not loaded.
 */
export function privateTurnRows(items: readonly PentacleInterpretedEvent[], working: boolean): Set<PentacleInterpretedEvent> {
  const hidden = new Set<PentacleInterpretedEvent>();
  let turn: PentacleInterpretedEvent[] | null = null;
  let kept = false;
  let notified = false;
  let idle = false;
  const settle = (open: boolean, end?: PentacleInterpretedEvent) => {
    const last = turn?.at(-1);
    const done = Boolean(last && nothingForUser(last.text));
    if (turn && last && (done || (open && working && notified))) {
      const own = turn.filter(item => (done && item === last) || recordKeeping(item.text));
      for (const item of own) hidden.add(item);
      if (end && !kept && own.length === turn.length) hidden.add(end);
    }
    turn = null;
  };
  for (const item of items) {
    const kind = String(item.event.kind || '').toUpperCase();
    if (kind === 'USER' || kind === 'TELL') {
      settle(false);
      if (item.hidden && kind === 'USER' && PRIVATE_NOTICE.test(noticeId(item))) [turn, kept, notified] = [[], false, true];
      idle = false;
    } else if (isSystemEndOfTurnEvent(item.event)) {
      settle(false, item);
      idle = true;
    } else if (idle && ownWake(item)) {
      [turn, kept, notified, idle] = [[], false, false, false];
    } else if (turn && item.displayRule === 'bubble:assistant' && kind === 'ASSIST_TEXT' && !item.hidden
      && !item.event.attachments?.length && !item.event.raw?.is_sidechain) {
      turn.push(item);
    } else if (!item.hidden && (item.displayRule.startsWith('bubble:') || item.displayRule === 'activity:question')) {
      kept = true;
    }
    if (kind !== 'SYSTEM') idle = false;
  }
  settle(true);
  return hidden;
}
