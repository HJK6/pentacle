import type {
  PentacleAgentQuestionOption,
  PentacleQuestionBlob,
  PentacleQuestionCard,
  PentacleQuestionCardBlock,
  PentacleQuestionCardKind,
  PentacleQuestionCardSecret,
  PentacleQuestionCardSecretView,
} from '../types/pentacle';

// Strict reader of the optional `card` object of a question envelope. Same rules as the phone's
// `parseQuestionCard`, so both clients read the same cards. Anything this build
// cannot read (unknown version, kind, block type, a missing or mistyped value, a limit
// breach) yields null and the generic question card is shown, still answerable.

type Obj = Record<string, unknown>;

const KINDS: readonly PentacleQuestionCardKind[] = ['approval', 'decision', 'action', 'input', 'check', 'review'];
const APPROVAL_SUBKINDS = ['spend', 'send', 'limit', 'permission', 'routine'];
const DESIGN_ID = /^[a-z0-9][a-z0-9-]{0,79}$/;
const HEX64 = /^[0-9a-f]{64}$/;
const STREAM_ID = /^[^\s:]+:[^\s:]+$/;
const REPORT_OPTIONS = ['accept', 'reject', 'feedback'];
const SECRET_NAME_PART = /^[a-z0-9][a-z0-9-]{0,39}$/;
const SECRET_FIELD_ID = /^[a-z0-9][a-z0-9-]{0,23}$/;
// Names every plain object already has; a field id among them is refused (same rule as the daemon's checker).
const SECRET_FIELD_ID_RESERVED = new Set(['constructor', '__proto__', '__defineGetter__', '__defineSetter__', '__lookupGetter__',
  '__lookupSetter__', 'hasOwnProperty', 'isPrototypeOf', 'propertyIsEnumerable', 'toLocaleString', 'toString', 'valueOf']);
export const SECRET_DECLINE_VALUE = 'none';
export const SECRET_DECLINE_LABEL = 'I don\u2019t have it';
const OPTION_KEYS = new Set(['label', 'value', 'description', 'group', 'chip', 'entry', 'image']);

const isObj = (value: unknown): value is Obj => !!value && typeof value === 'object' && !Array.isArray(value);
const isNum = (value: unknown): value is number => typeof value === 'number' && Number.isFinite(value);
const isPosInt = (value: unknown): value is number => typeof value === 'number' && Number.isInteger(value) && value > 0;

function keys(value: Obj, required: readonly string[], optional: readonly string[] = []) {
  const allowed = new Set([...required, ...optional]);
  return required.every((key) => Object.hasOwn(value, key)) && Object.keys(value).every((key) => allowed.has(key));
}

function line(value: unknown, max: number): value is string {
  return typeof value === 'string' && value.trim() === value && value.length > 0 && [...value].length <= max && !/[\r\n]/.test(value);
}

// A secret card's text may not begin or end with one of these, the same explicit set on the phone and in the
// daemon's checker: the union of JavaScript's \s and Python's isspace(), which each language's own trim disagrees on.
const SECRET_TEXT_EDGE = /^[\t-\r\x1c-\x20\x85\xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]|[\t-\r\x1c-\x20\x85\xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]$/;

function secretLine(value: unknown, max: number): value is string {
  return line(value, max) && !SECRET_TEXT_EDGE.test(value);
}

function list<T>(value: unknown, min: number, max: number, each: (item: unknown) => item is T): value is T[] {
  return Array.isArray(value) && value.length >= min && value.length <= max && value.every(each);
}

function blob(value: unknown): value is PentacleQuestionBlob {
  return isObj(value) && keys(value, ['sha', 'mime', 'bytes'])
    && typeof value.sha === 'string' && HEX64.test(value.sha)
    && (value.mime === 'image/png' || value.mime === 'image/jpeg') && isPosInt(value.bytes);
}

function block(value: unknown): value is PentacleQuestionCardBlock {
  if (!isObj(value) || typeof value.type !== 'string') return false;
  const { type } = value;
  const keysOf = (required: string[], optional: string[] = []) => keys(value, ['type', ...required], optional);
  switch (type) {
    case 'amount': return keysOf(['value', 'caption']) && line(value.value, 24) && line(value.caption, 60);
    case 'facts': return keysOf(['rows']) && list(value.rows, 1, 5, (row): row is Obj => isObj(row)
      && keys(row, ['label', 'value']) && line(row.label, 24) && line(row.value, 80));
    case 'text': return keysOf(['text'], ['label']) && line(value.text, 300) && (value.label === undefined || line(value.label, 24));
    case 'flag': return keysOf(['text']) && line(value.text, 160);
    case 'meter': return keysOf(['value', 'cap', 'caption'], ['proposed'])
      && [value.value, value.cap, ...(Object.hasOwn(value, 'proposed') ? [value.proposed] : [])].every((n) => isNum(n) && n >= 0 && n <= 100)
      && line(value.caption, 80);
    case 'steps': return keysOf(['items']) && list(value.items, 1, 5, (item): item is string => line(item, 80));
    case 'list': return keysOf(['style', 'label', 'items']) && (value.style === 'check' || value.style === 'bullet')
      && line(value.label, 40) && list(value.items, 1, 5, (item): item is string => line(item, 80));
    case 'link': return keysOf(['label', 'url']) && line(value.label, 40) && line(value.url, 500) && (value.url as string).startsWith('https://') && !/\s/.test(value.url as string);
    case 'image': return keysOf(['blob', 'alt'], ['title', 'lines']) && blob(value.blob) && line(value.alt, 80)
      && (value.title === undefined || line(value.title, 40))
      && (value.lines === undefined || list(value.lines, 0, 3, (item): item is string => line(item, 40)));
    case 'preview': return keysOf(['title', 'body'], ['meta', 'label']) && line(value.title, 60) && line(value.body, 160)
      && (value.meta === undefined || line(value.meta, 24)) && (value.label === undefined || line(value.label, 40));
    default: return false;
  }
}

function blocks(value: unknown, max: number, only?: string): value is PentacleQuestionCardBlock[] {
  return list(value, 0, max, (item): item is PentacleQuestionCardBlock => block(item) && (!only || (item as Obj).type === only));
}

function input(value: unknown) {
  if (!isObj(value) || !keys(value, ['type'], ['units', 'placeholder'])) return false;
  if (value.type !== 'number' && value.type !== 'text' && value.type !== 'code') return false;
  if (value.placeholder !== undefined && !line(value.placeholder, 40)) return false;
  if (value.units === undefined) return true;
  return value.type === 'number' && list(value.units, 1, 3, (unit): unit is string => line(unit, 6));
}

function uniqueViews(screens: unknown) {
  if (!Array.isArray(screens)) return false;
  const ids = screens.map((screen) => (isObj(screen) ? screen.view_id : undefined));
  return new Set(ids).size === ids.length;
}

function design(value: unknown) {
  if (!isObj(value) || !keys(value, ['project_id', 'design_id', 'revision_id', 'label', 'screens'], ['current'])) return false;
  if (value.current !== undefined && value.current !== null && typeof value.current !== 'boolean') return false;
  return typeof value.project_id === 'string' && DESIGN_ID.test(value.project_id)
    && typeof value.design_id === 'string' && DESIGN_ID.test(value.design_id)
    && typeof value.revision_id === 'string' && HEX64.test(value.revision_id)
    && line(value.label, 24)
    && uniqueViews(value.screens)
    && list(value.screens, 1, 12, (screen): screen is Obj => isObj(screen)
      && keys(screen, ['view_id', 'title', 'blob', 'w', 'h']) && typeof screen.view_id === 'string' && DESIGN_ID.test(screen.view_id)
      && line(screen.title, 60) && blob(screen.blob) && isPosInt(screen.w) && isPosInt(screen.h));
}

function report(value: unknown) {
  return isObj(value) && keys(value, ['asset_id', 'stream_id', 'revision', 'title'])
    && line(value.asset_id, 512) && typeof value.stream_id === 'string' && STREAM_ID.test(value.stream_id)
    && isPosInt(value.revision) && line(value.title, 80);
}

function secret(value: unknown): value is PentacleQuestionCardSecret {
  if (!isObj(value) || !keys(value, ['name', 'used_by', 'fields'])) return false;
  const parts = typeof value.name === 'string' ? value.name.split('/') : [];
  if (parts.length < 1 || parts.length > 4 || !parts.every((part) => SECRET_NAME_PART.test(part))) return false;
  if (!secretLine(value.used_by, 60)) return false;
  if (!list(value.fields, 1, 2, (field): field is Obj => isObj(field) && keys(field, ['id', 'label', 'secret'], ['placeholder'])
    && typeof field.id === 'string' && SECRET_FIELD_ID.test(field.id) && !SECRET_FIELD_ID_RESERVED.has(field.id) && secretLine(field.label, 40) && typeof field.secret === 'boolean'
    && (field.placeholder === undefined || secretLine(field.placeholder, 40)))) return false;
  const fields = value.fields as Obj[];
  return new Set(fields.map((field) => field.id)).size === fields.length && fields.some((field) => field.secret === true);
}

// Match the service grammar exactly. Never normalize the signed identity.
function isSecretViewName(name: unknown): name is string {
  if (typeof name !== 'string' || name.length > 1290 || !name.startsWith('/')) return false;
  const parts = name.slice(1).split('/');
  return parts.length >= 2 && parts.length <= 10 && parts[0].toLowerCase() !== 'aws' &&
    parts.every((part) => part !== '.' && part !== '..' && /^[A-Za-z0-9_.-]{1,128}$/.test(part));
}

function secretView(value: unknown): value is PentacleQuestionCardSecretView {
  if (!isObj(value) || !keys(value, ['store', 'name', 'asker_stream_id', 'asker_generation', 'asker_display_name', 'created_at', 'expires_at'])) return false;
  return value.store === 'ssm' && isSecretViewName(value.name)
    && typeof value.asker_stream_id === 'string' && STREAM_ID.test(value.asker_stream_id) && !/\s/.test(value.asker_stream_id)
    && typeof value.asker_generation === 'string' && !!value.asker_generation.trim()
    && typeof value.asker_display_name === 'string' && !!value.asker_display_name.trim()
    && Number.isSafeInteger(value.created_at) && Number.isSafeInteger(value.expires_at)
    && (value.created_at as number) > 0 && (value.expires_at as number) <= 8640000000000
    && (value.expires_at as number) - (value.created_at as number) === 600;
}

function entry(value: unknown) {
  return isObj(value) && keys(value, ['type', 'unit', 'min', 'max', 'step', 'initial']) && value.type === 'number'
    && typeof value.unit === 'string' && [...value.unit].length <= 4
    && [value.min, value.max, value.step, value.initial].every(isNum)
    && (value.step as number) > 0 && (value.min as number) <= (value.initial as number) && (value.initial as number) <= (value.max as number);
}

function optionsValid(raw: readonly unknown[]): raw is PentacleAgentQuestionOption[] {
  const rows = raw as Obj[];
  if (!rows.every((option) => isObj(option) && typeof option.value === 'string' && Object.keys(option).every((key) => OPTION_KEYS.has(key)))) return false;
  if (new Set(rows.map((option) => option.value)).size !== rows.length) return false;
  const extras = (option: Obj) => ['group', 'entry', 'image'].filter((key) => option[key] !== undefined);
  if (rows.some((option) => extras(option).length > 1)) return false;
  if (rows.some((option) => (option.group === undefined) !== (option.chip === undefined))) return false;
  if (rows.some((option) => option.group !== undefined && !(line(option.group, 40) && line(option.chip, 28)))) return false;
  const entries = rows.filter((option) => option.entry !== undefined);
  if (entries.length > 1 || entries.some((option) => !entry(option.entry))) return false;
  let at = 0;
  while (at < rows.length) {
    const group = rows[at].group;
    if (group === undefined) { at += 1; continue; }
    let end = at;
    while (end < rows.length && rows[end].group === group) end += 1;
    if (end - at < 2 || end - at > 3) return false;
    if (rows.some((option, position) => option.group === group && (position < at || position >= end))) return false;
    at = end;
  }
  const pictured = rows.filter((option) => option.image !== undefined);
  if (pictured.length !== 0 && pictured.length !== rows.length) return false;
  return pictured.every((option) => isObj(option.image) && keys(option.image, ['blob', 'alt']) && blob(option.image.blob) && line(option.image.alt, 80));
}

// Takes a question as delivered (its `card`, `response_mode` and options with extras).
export function parseQuestionCard(
  question: { card?: unknown; response_mode?: string; options?: readonly unknown[] } | null | undefined,
): PentacleQuestionCard | null {
  if (!question) return null;
  const raw = question.card;
  if (!isObj(raw)) return null;
  if (!keys(raw, ['v', 'kind'], ['subkind', 'recommended', 'deadline', 'blocks', 'blocks_after', 'input', 'design', 'report', 'secret', 'secret_view'])) return null;
  if (raw.v !== 1 || typeof raw.kind !== 'string' || !KINDS.includes(raw.kind as PentacleQuestionCardKind)) return null;
  const kind = raw.kind as PentacleQuestionCardKind;
  const options: readonly unknown[] = question.options ?? [];
  if (!Array.isArray(options)) return null;
  if (!optionsValid(options)) return null;
  const values = options.map((option) => option.value);
  if (raw.subkind !== undefined) {
    const ok = (kind === 'approval' && APPROVAL_SUBKINDS.includes(raw.subkind as string))
      || (kind === 'action' && raw.subkind === 'code')
      || (kind === 'review' && raw.subkind === 'report')
      || (kind === 'input' && (raw.subkind === 'secret' || raw.subkind === 'secret_view'));
    if (!ok) return null;
  }
  if (raw.deadline !== undefined && !line(raw.deadline, 60)) return null;
  if (raw.blocks !== undefined && !blocks(raw.blocks, 6)) return null;
  if (raw.blocks_after !== undefined && !blocks(raw.blocks_after, 2, 'text')) return null;
  if (raw.recommended !== undefined) {
    if (question.response_mode !== 'single_choice' || kind === 'check' || kind === 'review' || raw.subkind === 'routine') return null;
    if (typeof raw.recommended !== 'string' || !values.includes(raw.recommended)) return null;
  }
  // A secret entry card is never a text box: its own fields, a single choice of the one decline, no input.
  const isSecret = kind === 'input' && raw.subkind === 'secret';
  const isSecretView = kind === 'input' && raw.subkind === 'secret_view';
  if (isSecretView !== (raw.secret_view !== undefined)) return null;
  if (isSecretView) {
    if (!keys(raw, ['v', 'kind', 'subkind', 'secret_view']) || !secretView(raw.secret_view)
        || question.response_mode !== 'single_choice' || !Array.isArray(question.options) || options.length !== 1) return null;
    const decline = options[0] as unknown as Obj;
    if (!keys(decline, ['label', 'value']) || decline.value !== 'not_shown' || decline.label !== 'Don’t show') return null;
    return raw as unknown as PentacleQuestionCard;
  }
  if (isSecret !== (raw.secret !== undefined)) return null;
  if (isSecret) {
    if (!secret(raw.secret) || raw.input !== undefined || raw.recommended !== undefined || raw.design !== undefined || raw.report !== undefined) return null;
    if (question.response_mode !== 'single_choice' || options.length !== 1) return null;
    const decline = options[0] as unknown as Obj;
    if (!keys(decline, ['label', 'value']) || decline.value !== SECRET_DECLINE_VALUE || decline.label !== SECRET_DECLINE_LABEL) return null;
    return raw as unknown as PentacleQuestionCard;
  }
  if (raw.input !== undefined) {
    if (!(kind === 'input' || (kind === 'action' && raw.subkind === 'code')) || !input(raw.input)) return null;
  } else if (kind === 'input') return null;
  // A report review names a report row instead of a design.
  const isReport = kind === 'review' && raw.subkind === 'report';
  if ((kind === 'review' && !isReport) !== (raw.design !== undefined)) return null;
  if (raw.design !== undefined && !design(raw.design)) return null;
  if (isReport !== (raw.report !== undefined)) return null;
  if (raw.report !== undefined && !report(raw.report)) return null;
  if (kind === 'input' && (question.response_mode !== 'free_text' || options.length > 0)) return null;
  if (kind !== 'input' && question.response_mode !== 'single_choice' && !(kind === 'decision' && question.response_mode === 'multi_choice')) return null;
  if (kind === 'review' && !isReport && options.length !== 1) return null;
  if (isReport && values.join('\n') !== REPORT_OPTIONS.join('\n')) return null;
  if (raw.subkind === 'routine' && options.length !== 2) return null;
  return raw as unknown as PentacleQuestionCard;
}

/** Read only daemon question records, never message text, for a particular chat. */
export function parseSecretViewNotification(record: any, streamId: string, threadId?: string | null, generation?: string | null) {
  const question = record?.question;
  const card = parseQuestionCard(question);
  const view = card?.secret_view;
  const direct = view?.asker_stream_id === streamId;
  const home = question?.assistant_home === true && record?.surfaced_to_stream_id === streamId;
  if (record?.producer !== 'agent_question.v1' || !view || !streamId
      || (!direct && !home) || question?.producer_stream_id !== view.asker_stream_id
      || (direct && generation && view.asker_generation !== generation)
      || typeof question?.question_id !== 'string' || !question.question_id
      || typeof record?.notification_id !== 'string' || !record.notification_id) return null;
  const associations = [question.thread_id, question.current_thread_id, question.origin_thread_id, record.thread_id, record.origin_thread_id].filter(value => value != null);
  if (associations.some(value => typeof value !== 'string' || !value
      || (threadId ? value !== threadId : !(home && !direct)))) return null;
  const qState = question.state;
  const nState = record.state;
  let state: 'pending' | 'shown' | 'failed' | 'expired' | 'declined';
  if (qState === 'open' && nState === 'open') state = 'pending';
  else if (qState === 'expired' || nState === 'expired') state = 'expired';
  else if (qState === 'answered' || qState === 'consumed') {
    if (question.answer?.text === 'Shown') state = 'shown';
    else if (question.answer?.text === 'Failed') state = 'failed';
    else if (question.answer?.selections?.length === 1 && question.answer.selections[0] === 'not_shown') state = 'declined';
    else return null;
  } else return null;
  return { id: question.question_id as string, name: view.name, createdAt: view.created_at, state };
}
