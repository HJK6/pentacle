import type { PentacleInterpretedEvent } from './pentacleEventInterpreter';
import { isSystemEndOfTurnEvent } from './pentacleStreamReducer';

// The service's private notices to the lead of a thread. The notice itself is never shown.
const PRIVATE_NOTICE = /^(?:thread_status_reminder:|plus-lane-|plus-title-|home-question:)/;
const NOTICE_MARKER = /^\[pentacle-notice:([^\]\s]+)\]/;
// The service gives a lead these three sentences to end a turn that needs nothing from the user. Only a whole row counts.
const FIXED_LAST_LINE = /^(?:nothing new|next update in [0-9]{1,5} minutes?|that was the complete result)$/;

function noticeId(item: PentacleInterpretedEvent) {
  const envelope = item.event.message_envelope as { kind?: unknown; id?: unknown } | undefined;
  if (envelope?.kind === 'notice_marker') return String(envelope.id ?? '');
  return NOTICE_MARKER.exec(String(item.event.text || ''))?.[1] ?? '';
}

export function fixedLastLine(text: string) {
  return FIXED_LAST_LINE.test(text.replace(/[*_`>"“”]/g, '').split(/\s+/).join(' ').trim().replace(/[.!]+$/, '').toLowerCase());
}

// An agent's own timer or helper has ended. Claude puts this into the transcript itself.
function ownWake(item: PentacleInterpretedEvent) {
  return item.event.raw?.subtype === 'synthetic-user' && String(item.event.text || '').trimStart().startsWith('<task-notification>');
}

/**
 * The fixed last line of a turn that a private notice or the lead's own timer or helper began, with the turn's end if the
 * turn holds nothing else. Every other row stays, also while the lead still works, because a hidden request is far worse
 * than a visible note.
 */
export function privateTurnRows(items: readonly PentacleInterpretedEvent[]): Set<PentacleInterpretedEvent> {
  const hidden = new Set<PentacleInterpretedEvent>();
  let last: PentacleInterpretedEvent | null = null;
  let own = false;
  let rows = 0;
  let idle = false;
  const begin = (byService: boolean) => [last, own, rows, idle] = [null, byService, 0, false];
  const settle = (end?: PentacleInterpretedEvent) => {
    // The service names the line too, for a page that begins inside the turn and does not hold what began it.
    if (last && (own || last.event.raw?.private_last_line === true) && fixedLastLine(last.text)) {
      hidden.add(last);
      if (end && rows === 1) hidden.add(end);
    }
    own = false;
  };
  for (const item of items) {
    const kind = String(item.event.kind || '').toUpperCase();
    if (kind === 'USER' || kind === 'TELL') {
      settle();
      if (item.event.raw?.private_thread_start === true) hidden.add(item);
      begin(Boolean(item.hidden) && kind === 'USER' && PRIVATE_NOTICE.test(noticeId(item)));
    } else if (isSystemEndOfTurnEvent(item.event)) {
      settle(item);
      idle = true;
    } else if (idle && ownWake(item)) {
      begin(true);
    } else if (!item.hidden && (item.displayRule.startsWith('bubble:') || item.displayRule === 'activity:question')) {
      rows += 1;
      const plain = item.displayRule === 'bubble:assistant' && kind === 'ASSIST_TEXT' && !item.event.attachments?.length
        && !item.event.raw?.is_sidechain;
      last = plain ? item : null;
    }
    if (kind !== 'SYSTEM') idle = false;
  }
  settle();
  return hidden;
}
