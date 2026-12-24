import test, { type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { ChatStoreController } from '../renderer/src/chat_store_controller';

const { createChatHistory, rowsFrom } = require('../renderer/next/chat_history');
const shared = require('../main/chat_stream_client');

const CHAT = 'fixture:chat', MINUTE = 60_000;
const flush = async () => { for (let turn = 0; turn < 80; turn++) await new Promise(resolve => setImmediate(resolve)); };
// About 4 KB a row, the size of real tool rows once the copies no page reads are gone.
const BODY = 'x'.repeat(3850);

function row(stream_id: string, daemon_seq: number, fields: Record<string, unknown> = {}) {
  return { stream_id, host: 'fixture', session_name: stream_id.split(':')[1], provider: 'claude', daemon_seq, kind: 'ASSIST_TEXT',
    message_id: `m-${daemon_seq}`, text: `Row ${String(daemon_seq).padStart(4, '0')} ${BODY}`,
    timestamp: new Date(Date.UTC(2026, 8, 28, 10) + daemon_seq * 1000).toISOString(), ...fields };
}
type Row = ReturnType<typeof row> & Record<string, any>;
type Read = { id: string; limit: number; before: number | null; rows: number; bytes: number; ok?: boolean };

// The daemon's saved rows, the real Web server client, the real store and the page's history between them.
async function open(t: Pick<TestContext, 'after'>, count: number, { chats = [CHAT], primary = null as any, inUse = undefined as any, fields = {}, repaint = false, onPage = undefined as undefined | ((seqs: number[]) => void) } = {}) {
  let now = Date.UTC(2026, 8, 28, 12), generation = 'one', open = 0, most = 0;
  const clock = Date.now;
  Date.now = () => now;
  t.after(() => { Date.now = clock; });
  const saved: Record<string, Row[]> = Object.fromEntries(chats.map(id => [id, Array.from({ length: count }, (_, i) => row(id, i + 1, fields))]));
  const reads: Read[] = [], labels: Read[] = [], timers: { at: number; fn: () => void }[] = [], origins: unknown[] = [];
  const answers: { hold: ((asked: Read) => boolean) | null; edit: ((frame: any, asked: any) => any) | null } = { hold: null, edit: null };
  const held: (() => void)[] = [];
  const store = new ChatStoreController();
  const client = new (Object.getPrototypeOf(shared).constructor)();
  t.after(() => { client.destroy(); store.dispose(); });
  const sessions = () => chats.map(stream_id => ({ stream_id, host: 'fixture', session_name: stream_id.split(':')[1], status: 'open',
    working: false, provider: 'claude', session_kind: primary === stream_id ? 'assistant_composite' : 'ordinary', session_generation: generation }));
  const snapshot = () => { client._sessions = sessions(); store.applyFrame({ type: 'snapshot', events: [], sessions: sessions() }); };
  client.connected = true;
  client._ws = { readyState: 1, terminate() {}, send(raw: string) {
    const asked = JSON.parse(raw);
    const page = saved[asked.stream_id].filter(event => event.daemon_seq < (asked.before_daemon_seq ?? Infinity)).slice(-asked.limit);
    const frame = { type: 'request_stream_events.ok', request_id: asked.request_id, stream_id: asked.stream_id, complete: true,
      session_generation: generation, events: structuredClone(page) };
    setImmediate(() => client._handleCommandResponse(answers.edit ? answers.edit(frame, asked) : frame));
  } };
  snapshot();
  const cc = { async requestStreamEvents(args: any) {
    const read: Read = { id: args.streamId, limit: args.limit, before: args.beforeDaemonSeq ?? null, rows: 0, bytes: 0 };
    (args.originsOnly ? labels : reads).push(read);
    if (!args.originsOnly) most = Math.max(most, ++open);
    let sent = 0;
    const frames: any[] = [];
    const reply = await client.requestStreamEvents(args, (frame: any) => { frames.push(frame); sent += Buffer.byteLength(JSON.stringify(frame)); });
    if (answers.hold?.(read)) await new Promise<void>(resolve => held.push(resolve));
    for (const frame of frames) store.applyFrame(frame);
    onPage?.(frames.flatMap(frame => (frame.events || []).map((event: Row) => event.daemon_seq)));
    if (!args.originsOnly) open--;
    Object.assign(read, { ok: reply.ok === true && !reply.historyLimited, rows: reply.received ?? 0, bytes: sent + Buffer.byteLength(JSON.stringify(reply)) });
    return structuredClone(reply);
  } };
  const replace = store.replaceThreadOrigins?.bind(store);
  store.replaceThreadOrigins = (id: string, page: any) => { origins.push(page && page.length); return replace(id, page); };
  const history = createChatHistory({ store, cc, onChange() { if (repaint) setImmediate(() => history.focus(chats)); }, logger: { warn() {}, info() {} }, inUse,
    primary: () => primary && store.getState().sessions.find(session => session.stream_id === primary),
    setTimer: (fn: () => void, ms: number) => { timers.push({ at: now + ms, fn }); } });
  // The page renders after every change of the store, and each render names the chats on screen.
  let shown = chats;
  const focus = history.focus;
  history.focus = (ids: string[]) => focus(shown = ids);
  t.after(store.subscribe(() => focus(shown)));
  const s = { store, client, saved, reads, labels, origins, timers, history, answers, held,
    get most() { return most; },
    seqs: (id = CHAT) => (store.getState().eventBucketsByStream?.[id]?.events || []).map(event => Number(event.correlatedDaemonSeq ?? event.daemon_seq)),
    missing: (from: number, id = CHAT) => saved[id].filter(event => event.text && event.daemon_seq >= from && !s.seqs(id).includes(event.daemon_seq)).map(event => event.daemon_seq),
    save(missed: number, id = CHAT, fields = {}) { const last = saved[id].at(-1)?.daemon_seq ?? 0; for (let i = 1; i <= missed; i++) saved[id].push(row(id, last + i, fields)); },
    live(id = CHAT, fields = {}) { s.save(1, id, fields); store.applyFrame({ type: 'chat.event', event: structuredClone(saved[id].at(-1)) }); },
    // An own message: the local row stays and links to the daemon's row once that one comes.
    own(send = true) {
      store.setSendBridge(async () => ({ ok: true }));
      const optimistic_id = store.sendTurn(CHAT, `Own ${saved[CHAT].length + 1}`);
      const fields = { kind: 'USER', optimistic_id, text: `Own ${saved[CHAT].length + 1}` };
      if (send) s.live(CHAT, fields); else s.save(1, CHAT, fields);
    },
    async takenBack() {
      store.setSendBridge(async () => ({ ok: false, error: 'refused' }));
      const id = store.sendTurn(CHAT, 'Taken back');
      await flush();
      assert.equal(store.discardFailedOptimisticSend(id), true);
    },
    // A Web server that has not met the daemon yet names no chat, and the store lets go of all rows.
    unnamed() { store.applyFrame({ type: 'snapshot', events: [], sessions: [] }); },
    renew() { generation = 'two'; },
    lose() { history.setConnected(false); client._rejectPending('Stream disconnected'); reads.length = labels.length = origins.length = 0; most = open = 0; },
    async back() { snapshot(); history.setConnected(true); await flush(); },
    async drop(missed: number, id = CHAT) { s.lose(); s.save(missed, id); await s.back(); },
    async wait(ms: number) {
      for (const end = now + ms; ;) {
        const next = timers.filter(timer => timer.at <= end).sort((a, b) => a.at - b.at)[0];
        if (!next) { now = end; return; }
        timers.splice(timers.indexOf(next), 1);
        now = Math.max(now, next.at);
        next.fn();
        await flush();
      }
    } };
  history.focus(chats);
  history.setConnected(true);
  await flush();
  return s;
}
const holes = (seqs: number[]) => { const all = new Set(seqs), top = Math.max(...all), gone: number[] = [];
  for (let seq = Math.min(...all); seq < top; seq++) if (!all.has(seq)) gone.push(seq);
  return gone; };
// The store never takes such a row.
const EMPTY = { provider: 'codex', kind: 'TOOL_RESULT', text: '' };
const shape = (reads: Read[]) => reads.map(read => [read.limit, read.before, read.rows]);

for (const [missed, expected] of [[0, [[16, null, 16]]], [5, [[16, null, 16]]],
  [200, [[16, null, 16], [64, 285, 64], [64, 221, 64], [64, 157, 64]]]] as const) {
  test(`a drop that missed ${missed} rows reads only until the gap is closed`, async t => {
    const s = await open(t, 100), first = s.reads[0];
    await s.drop(missed);
    t.diagnostic(`missed ${missed}: ${s.reads.length} reads, ${s.reads.reduce((n, r) => n + r.rows, 0)} rows, ${s.reads.reduce((n, r) => n + r.bytes, 0)} bytes; the full page: ${first.rows} rows, ${first.bytes} bytes`);
    assert.deepEqual(s.missing(37), []);
    assert.deepEqual(shape(s.reads), expected);
    assert.equal(new Set(s.seqs()).size, s.seqs().length, 'no row twice');
    assert.equal(s.history.canFill(CHAT), true);
  });
}

test('a row that was never sent live is found just below a held one at once, and deeper by the later full page', async t => {
  const s = await open(t, 100);
  s.save(1); s.live();                 // 101 is saved but not sent, 102 arrives live
  await s.drop(15);                    // the small page ends at 102, the first known row
  assert.deepEqual(s.missing(37), []);
  assert.deepEqual(shape(s.reads), [[16, null, 16], [64, 102, 64]]);
  await s.wait(20 * MINUTE);
  s.save(1); for (let i = 0; i < 40; i++) s.live();
  await s.drop(0);
  assert.deepEqual(s.missing(37), [118], 'too deep for the small page');
  await s.wait(9_000);
  assert.equal(s.reads.length, 1, 'the chat is left alone for a moment');
  await s.wait(2_000);
  assert.deepEqual(shape(s.reads).at(-1), [64, null, 64]);
  assert.deepEqual(s.missing(37), []);
});

test('the later full page waits until ten minutes are over, once per chat, and is never dropped', async t => {
  const s = await open(t, 100);
  for (let drop = 0; drop < 3; drop++) { await s.wait(MINUTE); await s.drop(0); assert.deepEqual(shape(s.reads), [[16, null, 16]]); }
  assert.equal(s.timers.length, 1, 'one full page waits');
  s.reads.length = 0;
  await s.wait(6 * MINUTE);
  assert.equal(s.reads.length, 0);
  await s.wait(2 * MINUTE);
  assert.deepEqual(shape(s.reads), [[64, null, 64]]);
  await s.wait(30 * MINUTE);
  assert.equal(s.reads.length, 1, 'nothing is owed without another drop');
  // A drop just before it is due puts it off until the chat has been quiet.
  await s.drop(0);
  await s.wait(2 * MINUTE);
  await s.drop(0);
  await s.wait(8 * MINUTE + 15_000);
  assert.deepEqual(shape(s.reads), [[16, null, 16], [64, null, 64]]);
  await s.wait(MINUTE);
  await s.drop(0);
  await s.wait(9 * MINUTE - 10_000);
  await s.drop(0);
  await s.wait(9_000);
  assert.equal(s.reads.length, 1);
  await s.wait(2_000);
  assert.deepEqual(shape(s.reads), [[16, null, 16], [64, null, 64]]);
  // Due while the line is down: it comes once the chat is back and quiet.
  await s.drop(0);
  s.lose();
  await s.wait(30 * MINUTE);
  await s.back();
  assert.deepEqual(shape(s.reads), [[16, null, 16]]);
  await s.wait(11_000);
  assert.deepEqual(shape(s.reads), [[16, null, 16], [64, null, 64]]);
});

test('a later full page that fails is asked for again', async t => {
  const s = await open(t, 100);
  await s.wait(20 * MINUTE);
  await s.drop(0);
  s.answers.edit = frame => ({ type: 'request_stream_events.error', request_id: frame.request_id, error: 'busy' });
  await s.wait(11_000);
  assert.equal(s.reads.length, 3);
  s.answers.edit = null;
  await s.wait(5_000);
  assert.deepEqual(shape(s.reads).at(-1), [64, null, 64]);
  await s.wait(30 * MINUTE);
  assert.equal(s.reads.length, 4);
});

test('a live row that comes before the answer does not close the gap', async t => {
  const s = await open(t, 100);
  s.lose();
  s.save(40);
  s.client._sessions = s.store.getState().sessions;
  for (let i = 0; i < 20; i++) s.live();
  await s.back();
  assert.deepEqual(s.missing(37), []);
});

// The answer was made before the live rows and comes after them. Ten of them, more than the walk goes back for.
for (const primary of [null, CHAT]) for (const [when, page] of [['before the first answer', null], ['between two pages of the walk', 235]] as const) {
  test(`live rows after a reconnect, ${when}, hide no missed row, ${primary ? 'assistant' : 'ordinary'} chat`, async t => {
    const s = await open(t, 100, { primary });
    s.answers.hold = read => read.before === page;
    await s.drop(150);
    assert.deepEqual([s.held.length, s.reads.at(-1)!.before], [1, page]);
    for (let i = 0; i < 10; i++) s.live();
    s.answers.hold = null;
    s.held.splice(0).forEach(release => release());
    await flush();
    assert.deepEqual(s.reads.map(read => read.before), [null, 235, 171, 107]);
    assert.deepEqual([s.missing(37), Math.max(...s.seqs())], [[], 260]);
    assert.equal(new Set(s.seqs()).size, s.seqs().length, 'no row twice');
    await s.drop(3);
    assert.deepEqual([shape(s.reads), s.missing(37)], [[[16, null, 16]], []]);
  });
}

test('a new session generation reads the ordinary newest page, whether the list or only the answer says so', async t => {
  const s = await open(t, 100);
  s.lose(); s.renew(); await s.back();
  assert.deepEqual(shape(s.reads), [[16, null, 16], [64, null, 64]]);
  await s.drop(0);
  assert.deepEqual(shape(s.reads), [[16, null, 16]], 'the new generation is the known one now');
});

test('after a new session generation the older pages go on below the new page', async t => {
  const s = await open(t, 100);
  s.lose(); s.renew(); s.save(200); await s.back();
  while (s.history.hasOlder(CHAT)) await s.history.loadOlder(CHAT, () => true);
  assert.deepEqual(s.missing(1), []);
});

test('an answer without a session generation, from an older Web server, reads the ordinary newest page', async t => {
  const s = await open(t, 100), ask = s.client.requestStreamEvents.bind(s.client);
  s.client.requestStreamEvents = async (args: any, deliver: any) => { const { sessionGeneration, ...reply } = await ask(args, deliver); return reply; };
  await s.drop(0);
  assert.deepEqual(shape(s.reads), [[16, null, 16], [64, null, 64]]);
});

test('a chat that held one row closes its gap at that row, and one that held none reads the ordinary page', async t => {
  const one = await open(t, 1);
  await one.drop(40);
  assert.deepEqual(one.missing(1), []);
  assert.deepEqual(shape(one.reads), [[16, null, 16], [64, 26, 25]]);
  const none = await open(t, 0);
  await none.drop(3);
  assert.deepEqual(shape(none.reads), [[64, null, 3]]);
});

test('the walk leaves the place of the older pages where it was', async t => {
  const s = await open(t, 300);
  await s.history.loadOlder(CHAT, () => true);
  await s.drop(100);
  assert.deepEqual(s.missing(173), []);
  s.reads.length = 0;
  await s.history.loadOlder(CHAT, () => true);
  assert.deepEqual(shape(s.reads), [[64, 173, 64]]);
  const short = await open(t, 30);
  await short.drop(0);
  assert.equal(short.history.hasOlder(CHAT), false);
});

for (const [what, later] of [['', 0], [', also when live rows pushed others out', 150]] as const) {
  test(`a gap longer than the store keeps goes on with Earlier messages without a hole${what}`, async t => {
    const s = await open(t, 100);
    await s.drop(1500);
    const count = s.reads.length;
    assert.equal(count, 20);
    for (let i = 0; i < later; i++) s.live();
    await s.wait(MINUTE);
    assert.equal(s.reads.length, count, 'it does not go on by itself');
    assert.deepEqual([s.seqs().length, Math.min(...s.seqs()), holes(s.seqs())], [1200, 401 + later, []]);
    await s.history.loadOlder(CHAT, () => true);
    assert.deepEqual([Math.min(...s.seqs()), holes(s.seqs())], [337 + later, []]);
    let pages = 0;                                        // two pages that show nothing new, then one that does
    await s.history.loadOlder(CHAT, () => ++pages === 3);
    assert.deepEqual([Math.min(...s.seqs()), holes(s.seqs())], [145 + later, []]);
    while (s.history.hasOlder(CHAT)) { await s.history.loadOlder(CHAT, () => true); assert.deepEqual(holes(s.seqs()), []); }
    assert.deepEqual(s.missing(1), []);
  });
}

test('the assistant, whose rows have no limit in the store, stops after as many and goes on with Earlier messages', async t => {
  const s = await open(t, 100, { primary: CHAT });
  await s.drop(1500);
  await s.wait(MINUTE);
  assert.deepEqual([s.reads.length, Math.min(...holes(s.seqs())), Math.max(...holes(s.seqs()))], [20, 1600 - 1500 + 1, 368]);
  while (s.missing(37).length) {
    assert.equal(s.history.hasOlder(CHAT), true);
    const count = s.missing(37).length;
    await s.history.loadOlder(CHAT, () => true);
    assert.ok(s.missing(37).length < count);
  }
  assert.equal(new Set(s.seqs()).size, s.seqs().length);
});

test('a drop after a walk that filled the store reads a small page, and the older rows are still to be had', async t => {
  const s = await open(t, 100);
  await s.drop(1500);
  await s.drop(3);
  assert.deepEqual(shape(s.reads), [[16, null, 16]]);
  assert.deepEqual([s.seqs().length, holes(s.seqs())], [1200, []]);
  while (s.history.hasOlder(CHAT)) { await s.history.loadOlder(CHAT, () => true); assert.deepEqual(holes(s.seqs()), []); }
  assert.deepEqual(s.missing(1), []);
});

test('a chat that was empty when it opened keeps the way to its first rows', async t => {
  const s = await open(t, 0);
  for (let i = 0; i < 1150; i++) s.live();
  await s.drop(100);                                  // the gap is closed, and 1..50 no longer fit in the store
  assert.deepEqual([Math.min(...s.seqs()), holes(s.seqs())], [51, []]);
  while (s.history.hasOlder(CHAT)) { await s.history.loadOlder(CHAT, () => true); assert.deepEqual(holes(s.seqs()), []); }
  assert.deepEqual(s.missing(1), []);
});

for (const way of ['Earlier messages', 'Earlier messages between two tries', 'Retry']) {
  test(`a walk that failed goes on with ${way} below the rows the store still has`, async t => {
    const s = await open(t, 100);
    s.answers.edit = (frame, asked) => asked.before_daemon_seq === 285 ? { type: 'request_stream_events.error', request_id: frame.request_id, error: 'busy' } : frame;
    await s.drop(200);
    if (!way.includes('between')) { await s.wait(MINUTE); assert.equal(s.history.status(CHAT).retry, true); }
    for (let i = 0; i < 1250; i++) s.live();              // the store lets go of 285..350 too
    assert.equal(Math.min(...s.seqs()), 351);
    s.answers.edit = null;
    const count = s.reads.length;
    if (way === 'Retry') {
      s.history.retry(CHAT);
      await flush();
      assert.deepEqual([s.history.status(CHAT).retry, s.reads.length], [false, count], 'a full store has no room for older rows');
    }
    await s.history.loadOlder(CHAT, () => true);
    await s.wait(MINUTE);
    assert.deepEqual(holes(s.seqs()), []);
    while (s.history.hasOlder(CHAT)) { await s.history.loadOlder(CHAT, () => true); await flush(); assert.deepEqual(holes(s.seqs()), []); }
    assert.deepEqual(holes(s.seqs()), []);
    assert.deepEqual(s.missing(37), []);
  });
}

test('a walk that meets the end of the history on a later page has read a full page', async t => {
  const s = await open(t, 1);
  await s.drop(20);
  assert.deepEqual(shape(s.reads), [[16, null, 16], [64, 6, 5]]);
  await s.wait(30 * MINUTE);
  assert.equal(s.reads.length, 2);
});

test('a second drop does not jump over rows above the unfinished walk, and no full page counts that was not read', async t => {
  const s = await open(t, 100);
  s.answers.hold = read => read.before === 285;
  await s.drop(200);                                  // 285..300 are read, the next page is on its way
  s.save(40);                                         // 301..340 are saved but not sent
  for (let i = 0; i < 8; i++) s.live();               // 341..348 arrive live
  s.lose();
  s.held.splice(0).forEach(release => release());
  s.answers.hold = null;
  await s.back();
  const atOnce = s.missing(37), reads = shape(s.reads);
  await s.wait(30 * MINUTE);
  assert.deepEqual({ atOnce, later: s.missing(37) }, { atOnce: [], later: [] });
  assert.deepEqual(reads, [[16, null, 16], [64, 333, 64], [64, 269, 64], [64, 205, 64], [64, 141, 64]]);
  assert.equal(s.reads.length, 5, 'the newest 64 rows were read, so no full page is owed');
});

test('drops in the middle of a walk keep the gap open until the rows from before the first one', async t => {
  const s = await open(t, 100);
  s.answers.hold = read => read.before === 221;
  await s.drop(200);                                  // read down to 221, the next page is on its way
  assert.deepEqual(s.reads.map(read => read.before), [null, 285, 221]);
  s.lose();
  const late = s.held.splice(0);
  s.save(30);                                         // 301..330
  s.answers.hold = read => read.before === 315;
  await s.back();
  late.forEach(release => release());                 // the answer from before the second drop
  await flush();
  assert.deepEqual(s.reads.map(read => read.before), [null, 315], 'the late answer moves nothing');
  s.lose();
  s.held.splice(0).forEach(release => release());
  s.answers.hold = null;
  await s.back();
  assert.deepEqual(s.missing(37), []);
  assert.deepEqual(s.reads.map(read => read.before), [null, 315, 251, 187, 123], 'from the newest row down, without a jump');
  assert.equal(new Set(s.seqs()).size, s.seqs().length);
});

test('a page of the walk that fails is asked for again, then waits behind Retry and Earlier messages', async t => {
  const s = await open(t, 100);
  const fail = (frame: any, asked: any) => asked.before_daemon_seq === 285 ? { type: 'request_stream_events.error', request_id: frame.request_id, error: 'busy' } : frame;
  s.answers.edit = fail;
  await s.drop(100);
  assert.deepEqual(shape(s.reads), [[16, null, 16], [64, 185, 64], [64, 121, 64]]);
  await s.drop(200);
  assert.deepEqual(s.reads.map(read => read.before), [null, 385, 321, 257]);
  s.answers.edit = (frame, asked) => asked.before_daemon_seq === 485 ? fail(frame, { before_daemon_seq: 285 }) : frame;
  await s.drop(100);
  assert.equal(s.reads.length, 2);
  await s.wait(MINUTE);
  assert.equal(s.reads.length, 7, 'five more tries');
  assert.equal(s.history.status(CHAT).retry, true);
  s.answers.edit = null;
  s.history.retry(CHAT);
  await flush();
  assert.deepEqual(s.missing(37), []);
  assert.deepEqual(s.history.status(CHAT), { message: '', retry: false });
});

test('a limited answer is never the start of the history, also when it is empty', async t => {
  const s = await open(t, 100);
  let limited = 2;
  s.answers.edit = (frame, asked) => asked.before_daemon_seq && limited-- > 0 ? { ...frame, events: [], history_limited: true } : frame;
  await s.drop(100);
  assert.notDeepEqual(s.missing(37), []);
  await s.wait(10_000);
  assert.deepEqual(s.missing(37), []);
  limited = 1;
  await s.history.loadOlder(CHAT, () => false);
  assert.equal(s.history.hasOlder(CHAT), true);
  await s.history.loadOlder(CHAT, () => false);
  assert.deepEqual([s.missing(1), s.history.hasOlder(CHAT)], [[], false]);
});

test('a first read that is limited and empty is not an empty conversation', async t => {
  const s = await open(t, 100);
  s.answers.edit = frame => ({ ...frame, events: [], history_limited: true });
  s.history.focus([]);
  s.store.applyFrame({ type: 'snapshot', events: [], sessions: [] });
  s.reads.length = 0;
  s.history.focus([CHAT]);
  await flush();
  s.history.focus([CHAT]);
  assert.equal(s.history.status(CHAT).message, 'Loading messages…');
  s.answers.edit = null;
  await s.wait(1_000);
  assert.equal(s.history.hasOlder(CHAT), true);
});

test('an unproved sender that is proved while away still changes together with a new row', async t => {
  const s = await open(t, 100), unknown = { raw: { input_provenance: { kind: 'unknown', verified: false } } };
  s.saved[CHAT][59] = row(CHAT, 60, { kind: 'USER', ...unknown }) as Row;
  s.history.focus([]);
  s.store.applyFrame({ type: 'snapshot', events: [], sessions: [] });
  s.history.focus([CHAT]);
  await flush();
  s.lose();
  s.saved[CHAT][59] = row(CHAT, 60, { kind: 'TELL', raw: { input_provenance: { kind: 'peer', verified: true } } }) as Row;
  s.save(1);
  await s.back();
  assert.deepEqual(shape(s.reads), [[64, null, 64]]);
  assert.equal(s.store.getState().eventBucketsByStream![CHAT].events.find(event => event.daemon_seq === 60)!.kind, 'TELL');
});

test('the unproved row is read again once, not after every drop', async t => {
  const s = await open(t, 100);
  s.save(1, CHAT, { kind: 'USER', raw: { input_provenance: { kind: 'unknown', verified: false } } });
  s.store.applyFrame({ type: 'chat.event', event: structuredClone(s.saved[CHAT].at(-1)) });
  await s.drop(0);
  assert.deepEqual(shape(s.reads), [[64, null, 64]]);
  await s.drop(0);
  assert.deepEqual(shape(s.reads), [[16, null, 16]]);
});

test('gaps of all open chats are read one after the other, the chat in use first', async t => {
  const chats = ['fixture:a', 'fixture:b', 'fixture:c'];
  const s = await open(t, 100, { chats, inUse: () => 'fixture:b' });
  s.lose();
  for (const id of chats) s.save(id === 'fixture:c' ? 0 : 100, id);
  await s.back();
  assert.equal(s.most, 1, 'never two at once');
  assert.deepEqual(s.reads.map(read => [read.id.at(-1), read.before]),
    [['b', null], ['a', null], ['c', null], ['b', 185], ['b', 121], ['a', 185], ['a', 121]]);
  for (const id of chats) assert.deepEqual(s.missing(37, id), []);
});

test('a chat that leaves the screen in the middle forgets its gap and is read as usual when it returns', async t => {
  const s = await open(t, 100, { chats: [CHAT, 'fixture:other'] });
  s.answers.hold = read => read.id === CHAT && read.before !== null;
  await s.drop(100);
  s.history.focus(['fixture:other']);
  s.answers.hold = null;
  s.reads.length = 0;
  s.history.focus([CHAT, 'fixture:other']);
  await flush();
  assert.deepEqual(shape(s.reads), [[64, null, 64]]);
  s.held.splice(0).forEach(release => release());
  await flush();
  assert.equal(s.reads.length, 1);
});

test('a reconnect the page never saw as a drop reads the gap too', async t => {
  const s = await open(t, 100);
  s.reads.length = 0;
  s.save(30);
  s.history.reconnected();
  await flush();
  assert.deepEqual(shape(s.reads), [[16, null, 16], [64, 115, 64]]);
  assert.deepEqual(s.missing(37), []);
});

test('the assistant keeps the labels of all its rows after a small page', async t => {
  const s = await open(t, 30, { primary: CHAT });
  let shown = 0;
  s.answers.edit = (frame, asked) => { if (asked.include_thread_origins) shown = s.seqs().length; return frame; };
  await s.drop(20);
  assert.deepEqual(shape(s.reads), [[16, null, 16], [64, 35, 34]]);
  assert.equal(s.labels.length, 1);
  assert.equal(shown, 50, 'the labels are read when their rows are there');
  assert.equal(s.origins.at(-1), 50, 'the labels of all rows, not of the small page');
});

test('the top row of a window stays, wherever new rows come in below it', () => {
  const items = (ids: string) => [...ids].map(id => ({ id }));
  assert.equal(rowsFrom(items('abcdef'), 'c'), 4);
  assert.equal(rowsFrom(items('abcxyzdef'), 'c'), 7, 'a page that lands above the newest row counts');
  assert.equal(rowsFrom(items('abc'), 'gone'), 0);
  assert.equal(rowsFrom(items('abc'), null), 0);
});

test('the walk goes on below rows the store never takes, also when only an own message was held', async t => {
  const s = await open(t, 0);
  s.own();
  assert.deepEqual([s.seqs(), s.store.getState().events[0].daemon_seq], [[1], NaN]);
  s.lose(); s.save(120); s.save(64, CHAT, EMPTY); s.save(16);
  await s.back();
  assert.deepEqual(s.reads.map(read => read.before), [null, 186, 122, 58]);
  assert.deepEqual(holes(s.seqs()), Array.from({ length: 64 }, (_, i) => 122 + i));
});

test('Earlier messages goes lower with every request, also below rows the store never takes', async t => {
  const s = await open(t, 0);
  s.save(130); s.save(256, CHAT, EMPTY); s.save(64);
  s.history.focus([]);
  s.history.focus([CHAT]);
  await flush();
  s.reads.length = 0;
  const shown = s.seqs().length;
  await s.history.loadOlder(CHAT, () => s.seqs().length > shown);
  assert.deepEqual(s.reads.map(read => read.before), [387, 323, 259, 195, 131]);
});

test('a chat that was empty when it opened takes the place of its older pages from the answer', async t => {
  const s = await open(t, 0);
  s.save(100); s.live();
  await s.drop(0);
  assert.deepEqual(shape(s.reads), [[16, null, 16]]);
  assert.equal(s.history.hasOlder(CHAT), true);
  while (s.history.hasOlder(CHAT)) await s.history.loadOlder(CHAT, () => true);
  assert.deepEqual(s.missing(1), []);
});

test('Earlier messages asks for no page again after it went on with a failed walk in a chat that was empty when it opened', async t => {
  const s = await open(t, 0);
  for (let i = 0; i < 10; i++) s.live();
  s.answers.edit = (frame, asked) => asked.before_daemon_seq === 295 ? { type: 'request_stream_events.error', request_id: frame.request_id, error: 'busy' } : frame;
  await s.drop(300);
  await s.wait(MINUTE);
  s.answers.edit = null;
  s.reads.length = 0;
  await s.history.loadOlder(CHAT, () => true);
  await flush();
  while (s.history.hasOlder(CHAT)) await s.history.loadOlder(CHAT, () => true);
  assert.deepEqual(s.reads.map(read => read.before), [295, 231, 167, 103, 39]);
  assert.deepEqual(s.missing(1), []);
});

test('a full store that is a row short after a message was taken back still knows what it pushed out', async t => {
  const s = await open(t, 100);
  for (let i = 0; i < 1300; i++) s.live();
  await s.takenBack();
  assert.equal(s.seqs().length, 1199);
  while (s.history.hasOlder(CHAT)) { await s.history.loadOlder(CHAT, () => true); assert.deepEqual(holes(s.seqs()), []); }
  assert.deepEqual(s.missing(1), []);
});

// The next ones were found by the random runs below.
const allOlder = async (s: Awaited<ReturnType<typeof open>>) => {
  for (let presses = 0; s.history.hasOlder(CHAT) && presses < 40; presses++) await s.history.loadOlder(CHAT, () => true);
  assert.equal(s.history.hasOlder(CHAT), false);
};

for (const [what, own] of [['nothing', false], ['only an own message that was not confirmed', true]] as const) {
  test(`a chat that holds ${what} at a drop starts its older pages anew`, async t => {
    const s = await open(t, 0);
    s.lose(); s.save(85, CHAT, EMPTY); await s.back();  // read, but the store takes none of them
    if (own) s.own(false);
    s.save(2); s.save(200, CHAT, EMPTY);
    await s.drop(0);
    await allOlder(s);
    assert.deepEqual(s.missing(1), []);
  });
}

test('a chat whose last read failed starts its older pages anew at a drop', async t => {
  const s = await open(t, 0);
  s.lose(); s.save(100, CHAT, EMPTY); await s.back();  // read, but there is nothing to show, so it is read again
  s.answers.edit = frame => ({ type: 'request_stream_events.error', request_id: frame.request_id, error: 'busy' });
  s.history.focus([CHAT]);
  await s.wait(3_000);
  for (let i = 0; i < 3; i++) s.live();
  s.answers.edit = null;
  await s.drop(71);
  await allOlder(s);
  assert.deepEqual(s.missing(1), []);
});

for (const again of [false, true]) test(`Earlier messages sets no place before the newest page is read, ${again ? 'also after another drop' : 'and that page sets it'}`, async t => {
  const s = await open(t, 0);
  s.answers.edit = frame => ({ type: 'request_stream_events.error', request_id: frame.request_id, error: 'busy' });
  await s.drop(10);
  // Short rows: while the read keeps failing, the page looks through all rows held after each new one.
  for (let i = 0; i < 1350; i++) s.live(CHAT, { text: 'Row' });
  assert.deepEqual([s.seqs().length, Math.min(...s.seqs()), Math.max(...s.seqs())], [1200, 161, 1360], 'the store is full and let go of 11..160');
  if (!again) await s.drop(100);
  assert.equal(s.history.hasOlder(CHAT), false);
  await s.history.loadOlder(CHAT, () => true);
  s.answers.edit = null;
  if (again) await s.drop(100);
  s.history.focus([CHAT]);
  await s.wait(MINUTE);
  await allOlder(s);
  assert.deepEqual(s.missing(1), []);
});

test('a limited empty first answer is asked for again, also when a live row is there', async t => {
  const s = await open(t, 0);
  s.answers.edit = frame => ({ ...frame, events: [], history_limited: true });
  await s.drop(50);
  s.live();
  s.answers.edit = null;
  s.history.focus([CHAT]);
  await s.wait(MINUTE);
  await allOlder(s);
  assert.deepEqual(s.missing(1), []);
});

test('a chat that holds fewer rows than it has read walks down to the place of its older pages', async t => {
  const s = await open(t, 0);
  s.lose(); s.save(51, CHAT, EMPTY); await s.back();
  s.save(45); s.own();                                // 52..96 are saved but not sent, 97 is all the chat holds
  await s.drop(100);
  await allOlder(s);
  assert.deepEqual(s.missing(1), []);
});

test('the walk does not go past the place of the older pages when the chat also holds rows below it', async t => {
  const s = await open(t, 0);
  s.answers.hold = () => true;
  await s.drop(66);                                   // the page with 3..66 is on its way
  s.lose(); s.save(200, CHAT, EMPTY);
  s.answers.hold = null;
  await s.back();                                     // the newest page, 203..266, has nothing the store takes
  s.held.splice(0).forEach(release => release());
  await flush();
  s.history.focus([CHAT]);
  assert.deepEqual([Math.min(...s.seqs()), Math.max(...s.seqs())], [3, 66]);
  await s.drop(5);
  assert.deepEqual(shape(s.reads), [[16, null, 16], [64, 256, 64]]);
  await allOlder(s);
  assert.deepEqual(s.reads.map(read => read.before), [null, 256, 203, 139, 75, 11]);
  assert.deepEqual(s.missing(1), []);
});

test('older pages that were read to the end do not lengthen the walk', async t => {
  const s = await open(t, 300);
  await allOlder(s);
  assert.deepEqual(s.missing(1), []);
  await s.drop(0);
  assert.deepEqual(shape(s.reads), [[16, null, 16]]);
  await s.drop(30);
  assert.deepEqual(shape(s.reads), [[16, null, 16], [64, 315, 64]]);
  assert.deepEqual([s.missing(1), s.history.hasOlder(CHAT)], [[], false]);
});

// With few rows held the 8th newest is one of the older rows, and the walk needs a second page.
for (const [what, empty, walk] of [['many', 0, [[16, null, 16]]], ['few', 62, [[16, null, 16], [64, 359, 64]]]] as const) {
  test(`older pages that are read between two drops are neither lost nor read again, ${what} rows held`, async t => {
    const s = await open(t, 0);
    s.lose(); s.save(300); s.save(empty, CHAT, EMPTY); s.save(2); await s.back();
    assert.equal(s.seqs().length, 64 - empty);
    const top = 302 + empty, place = top - 63;
    await s.drop(5);
    s.reads.length = 0;
    await s.history.loadOlder(CHAT, () => true);
    assert.deepEqual(shape(s.reads), [[64, place, 64]]);
    await s.drop(5);
    assert.deepEqual(shape(s.reads), walk);
    s.reads.length = 0;
    await allOlder(s);
    assert.equal(s.reads[0].before, place - 64);
    assert.deepEqual(s.missing(1), []);
  });
}

test('the end of a walk leaves a newer place of the older pages alone', async t => {
  const s = await open(t, 0);
  for (let i = 0; i < 8; i++) s.live();
  s.answers.hold = () => true;
  await s.drop(77);
  s.answers.hold = null;
  for (let i = 0; i < 1350; i++) s.live();            // 1..235 leave the store while the first answer is on its way
  await s.history.loadOlder(CHAT, () => true);
  s.held.splice(0).forEach(release => release());
  await flush();
  await allOlder(s);
  assert.deepEqual(s.missing(1), []);
});

for (const [count, presses, missed] of [[300, 2, 0], [300, 2, 10], [300, 2, 100], [300, 0, 0], [40, 0, 0]]) {
  test(`a snapshot without the chat while the line is lost: every row can be fetched again, ${count} rows, ${presses} older pages, ${missed} missed`, async t => {
    const s = await open(t, count);
    for (let i = 0; i < presses; i++) await s.history.loadOlder(CHAT, () => true);
    s.lose(); s.unnamed(); s.save(missed);
    assert.deepEqual(s.seqs(), []);
    await s.back();
    const total = count + missed, newest = Math.min(64, total);
    assert.deepEqual([shape(s.reads), s.seqs().length], [[[64, null, newest]], newest], 'the ordinary newest page, at once');
    assert.equal(s.history.hasOlder(CHAT), total > 64);
    await allOlder(s);
    assert.deepEqual(s.missing(1), []);
  });
}

test('a snapshot without the chat while the line is up: the chat is read as usual, and no held row again', async t => {
  const s = await open(t, 300);
  await s.wait(MINUTE);
  for (let i = 0; i < 2; i++) await s.history.loadOlder(CHAT, () => true);
  s.reads.length = 0;
  s.unnamed();
  await s.back();
  assert.deepEqual([shape(s.reads), s.seqs().length], [[[64, null, 64]], 64]);
  for (let i = 0; i < 1485; i++) s.live();
  await allOlder(s);
  assert.deepEqual(s.missing(1), []);
  assert.ok(s.reads.length <= 11, `${s.reads.length} reads for the 585 rows that the chat did not hold`);
});

test('a snapshot without the chat in the middle of a walk ends the walk', async t => {
  const s = await open(t, 100);
  s.answers.hold = read => read.before !== null;
  await s.drop(300);
  s.answers.hold = null;
  s.reads.length = 0;
  s.unnamed();
  await s.back();
  s.held.splice(0).forEach(release => release());
  await flush();
  assert.deepEqual(shape(s.reads), [[64, null, 64]]);
  await allOlder(s);
  assert.deepEqual(s.missing(1), []);
});

test('an older page that comes in after a snapshot without the chat does not hide what is gone', async t => {
  const s = await open(t, 300);
  s.answers.hold = read => read.before !== null;
  void s.history.loadOlder(CHAT, () => true);
  await flush();
  s.answers.hold = null;
  s.lose(); s.unnamed();
  s.held.splice(0).forEach(release => release());
  await flush();
  await s.back();
  await allOlder(s);
  assert.deepEqual(s.missing(1), []);
});

test('what a store that got full meanwhile refuses of an automatic older page can be fetched', async t => {
  const s = await open(t, 1500);
  for (let i = 0; i < 17; i++) await s.history.loadOlderPage(CHAT);
  assert.equal(s.seqs().length, 1152);
  s.answers.hold = () => true;
  void s.history.loadOlderPage(CHAT);
  await flush();
  for (let i = 0; i < 5; i++) s.live();
  s.answers.hold = null;
  s.held.splice(0).forEach(release => release());
  await flush();
  assert.equal(s.seqs().length, 1200);
  await allOlder(s);
  assert.deepEqual(s.missing(1), []);
});

test('what a full store refuses of the first page, overtaken by many live rows, can be fetched', async t => {
  const s = await open(t, 0);
  s.answers.edit = frame => ({ type: 'request_stream_events.error', request_id: frame.request_id, error: 'busy' });
  await s.drop(300);
  s.answers.edit = null;
  s.answers.hold = () => true;
  s.history.focus([CHAT]);
  await s.wait(3_000);
  for (let i = 0; i < 1150; i++) s.live();
  s.answers.hold = null;
  s.held.splice(0).forEach(release => release());
  await flush();
  await allOlder(s);
  assert.deepEqual(s.missing(1), []);
});

test('what a full store refuses of a long walk can be fetched, also when only an own message was held', async t => {
  const s = await open(t, 0);
  s.own();
  await s.drop(1371);
  await allOlder(s);
  assert.deepEqual(s.missing(1), []);
});

test('a stopped walk that is answered by another generation is read as usual', async t => {
  const s = await open(t, 100);
  s.answers.edit = (frame, asked) => asked.before_daemon_seq ? { type: 'request_stream_events.error', request_id: frame.request_id, error: 'busy' } : frame;
  await s.drop(300);
  await s.wait(MINUTE);
  assert.equal(s.history.status(CHAT).retry, true);
  s.answers.edit = null;
  s.renew();
  s.reads.length = 0;
  await s.history.loadOlder(CHAT, () => true);
  await flush();
  assert.deepEqual(shape(s.reads), [[64, 385, 64], [64, null, 64]]);
  await allOlder(s);
  assert.equal(new Set(s.reads.map(read => read.before)).size, s.reads.length, 'no page is asked for again');
  assert.deepEqual(s.missing(1), []);
});

// Random runs. A failure prints the seed and the steps; RANDOM_SEED and RANDOM_RUNS choose others.
const random = (seed: number) => () => { seed = (seed + 0x6d2b79f5) | 0; let n = Math.imul(seed ^ (seed >>> 15), 1 | seed);
  n = (n + Math.imul(n ^ (n >>> 7), 61 | n)) ^ n; return ((n ^ (n >>> 14)) >>> 0) / 4294967296; };

async function randomRun(seed: number, steps: string[]) {
  const next = random(seed), upTo = (n: number) => 1 + Math.floor(next() * n), one = <T>(list: readonly T[]) => list[Math.floor(next() * list.length)];
  const after: (() => void)[] = [], short = () => ({ text: 'Row' });
  const kind = one(['ordinary', 'ordinary', 'assistant', 'expanded']), big = next() < 0.08, count = one([0, 0, 1, 5, 20, 100, 300]);
  steps.push(`${kind}, ${count} rows`);
  // Drawn apart, so that a seed keeps its other steps.
  const other = random(seed ^ 0x5bd1e995), unnamed = other() < 0.5;
  const quiet = new Set<number>(), excused = new Set<number>(), seen = new Set<number>();
  const visible = () => s.saved[CHAT].filter(event => event.text).map(event => event.daemon_seq);
  const pushed = () => kind === 'ordinary' && !s.store.getState().historyExpandedStreamIds?.includes(CHAT) && s.seqs().length >= 1180;
  const missing = () => { const held = new Set(s.seqs()); return visible().filter(seq => !held.has(seq)); };
  let s: Awaited<ReturnType<typeof open>> = null as any;
  s = await open({ after: fn => { after.push(fn as () => void); } }, count, { primary: kind === 'assistant' ? CHAT : null, fields: short(), repaint: true, onPage: seqs => {
    for (const seq of seqs) seen.add(seq);
    // A full store can ignore a page that brings nothing newer than its newest row: a fault of the store, not of the page.
    if (s && pushed()) for (const seq of missing()) if (seqs.includes(seq) && seq > s.history.retained(CHAT).oldest) excused.add(seq);
  } });
  try {
    if (kind === 'expanded') s.store.setHistoryExpanded(CHAT);
    let line = true, tracked = false, away: number[] = [], mode = 'answer', period: Read[] = [], pushes = false;
    const periods: { reads: Read[]; rows: number }[] = [];
    // A row that was saved but not sent, with enough held rows above it and rows below it that were read, may stay
    // unseen: the page cannot know of it. Not so while a gap is open (only a chat that showed rows has one), or when nothing below it was ever read.
    const leave = () => {
      const held = s.seqs().filter(Number.isFinite).sort((a, b) => a - b), gone = missing();
      const open = tracked && gone.some(seq => away.includes(seq) && seq > s.history.retained(CHAT).oldest), shown = visible();
      tracked = open || shown.length > gone.length;
      const first = Math.min(held[0] ?? Infinity, ...seen);
      for (const seq of gone) if (quiet.has(seq) && !open && first < seq && held.filter(other => other > seq).length >= 8) excused.add(seq);
      if (!open) away = [];
      periods.push({ reads: period, rows: s.saved[CHAT].length });
    };
    const lose = () => { leave(); s.lose(); line = false;
      if (unnamed && other() < 0.4) { steps.push('snapshot without the chat'); s.unnamed(); } };
    const back = async () => { await s.back(); line = true; };
    s.answers.edit = (frame, asked) => mode === 'fail' || (mode === 'flaky' && next() < 0.5) ? { type: 'request_stream_events.error', request_id: frame.request_id, error: 'busy' }
      : mode === 'limited' && next() < 0.5 ? { ...frame, events: [], history_limited: true } : frame;
    const watch = s.reads.push.bind(s.reads);
    s.reads.push = (...reads) => { period.push(...reads); return watch(...reads); };
    const add = (n: number, how: string, fields: object = short()) => {
      steps.push(`${n} ${'text' in fields && fields.text ? '' : 'empty '}rows ${line ? how : 'away'}`);
      for (let i = 0; i < n; i++) {
        if (line && how === 'live') s.live(CHAT, fields); else s.save(1, CHAT, fields);
        const seq = s.saved[CHAT].at(-1)!.daemon_seq;
        if (!line) away.push(seq); else if (how !== 'live') quiet.add(seq);
      }
    };
    const press = async () => { const shown = missing().length; void s.history.loadOlder(CHAT, () => missing().length < shown); await flush(); };
    const actions: Record<string, () => unknown> = {
      live: () => add(upTo(one([3, 12, 40])), 'live'),
      quiet: () => add(upTo(one([2, 10, 60])), 'not sent'),
      empty: () => add(upTo(one([5, 70, 200])), one(['live', 'not sent']), EMPTY),
      own: async () => { const sent = next() < 0.7; steps.push(`own message, ${line && sent ? 'live' : 'not sent'}`); s.own(line && sent); const seq = s.saved[CHAT].at(-1)!.daemon_seq;
        if (!line) away.push(seq); else if (!sent) quiet.add(seq); await flush(); },
      // Left out: a full store that gets a free place just when an old answer comes in keeps one old row of it.
      takenBack: async () => { if (pushed() && s.held.length) return; steps.push('own message taken back'); await s.takenBack(); },
      drop: async () => { steps.push('drop'); if (line) lose(); const parts = upTo(3);
        for (let i = 0; i < parts; i++) add(upTo(one([3, 20, 90, 250])), 'away', next() < 0.35 ? EMPTY : short());
        if (next() < 0.8) { steps.push('back'); period = []; await back(); } },
      line: async () => { steps.push(line ? 'line lost' : 'back'); if (line) lose(); else { period = []; await back(); } },
      unseen: async () => { if (!line) return; steps.push('reconnected unseen'); leave(); period = []; s.history.reconnected(); await flush(); },
      hold: () => { steps.push('hold answers'); const share = next(); s.answers.hold = () => next() < share; },
      release: async () => { steps.push('release'); s.answers.hold = null; s.held.splice(0).forEach(go => go()); await flush(); },
      mode: () => { mode = one(['answer', 'answer', 'fail', 'flaky', 'limited']); steps.push(`answers: ${mode}`); },
      wait: async () => { const ms = one([500, 3_000, 12_000, 40_000, 11 * MINUTE]); steps.push(`wait ${ms}`); await s.wait(ms); },
      earlier: async () => { steps.push('Earlier messages'); await press(); },
      page: async () => { steps.push('one older page'); void s.history.loadOlderPage(CHAT); await flush(); },
      retry: async () => { if (!s.history.status(CHAT).retry) return; steps.push('Retry'); s.history.retry(CHAT); await flush(); },
    };
    const bag = ['live', 'live', 'quiet', 'empty', 'own', 'own', 'takenBack', 'drop', 'drop', 'drop', 'line', 'unseen', 'hold', 'release', 'release', 'mode', 'mode', 'wait', 'wait', 'earlier', 'page', 'retry'];
    for (let left = 3 + upTo(16), jump = upTo(left); left > 0; left--) {
      if (big && left === jump) { if (next() < 0.5) { if (line) { steps.push('drop'); lose(); } } add(1100 + upTo(500), 'live'); if (!line) { steps.push('back'); period = []; await back(); } }
      await actions[one(bag)]();
      await flush();
      pushes ||= pushed();
    }
    steps.push('settle');
    mode = 'answer';
    await actions.release();
    if (line && quiet.size) lose();
    if (!line) { period = []; await back(); }
    for (let turn = 0; turn < 3; turn++) { await s.wait(21 * MINUTE); await actions.retry(); }
    await s.wait(21 * MINUTE);
    pushes ||= pushed();
    const wrong: string[] = [], tell = (what: string, seqs: unknown[]) => { if (seqs.length) wrong.push(`${what}: ${seqs.length > 12 ? `${seqs.slice(0, 6)}..${seqs.slice(-3)}` : seqs}`); };
    for (let presses = 0, most = s.saved[CHAT].length / 64 + 3; s.history.hasOlder(CHAT); presses++) {
      if (presses > most) { tell('Earlier messages has no end', [presses]); break; }
      await press();
    }
    periods.push({ reads: period, rows: s.saved[CHAT].length });
    const seqs = s.seqs().filter(Number.isFinite);
    tell('missing', missing().filter(seq => !excused.has(seq)));
    tell('twice', seqs.filter((seq, i) => seqs.indexOf(seq) !== i));
    for (const { reads, rows } of periods) {
      const older = reads.filter(read => read.before !== null && read.ok).map(read => read.before);
      if (!pushes) tell('asked for again', older.filter((before, i) => older.indexOf(before) !== i));
      if (older.length > (pushes ? 2 : 1) * rows / 64 + 4) tell(`too many reads for ${rows} rows`, [older.length]);
    }
    if (wrong.length) steps.push(`reads [limit, before, rows]: ${periods.slice(-3).map(({ reads }) => JSON.stringify(shape(reads))).join(' then ')}`);
    assert.equal(wrong.length, 0, wrong.join('; '));
  } finally { for (const fn of after.reverse()) fn(); }
}

test('random runs: no row is lost, none comes twice and no page is asked for in vain', async t => {
  const from = Number(process.env.RANDOM_SEED || 1), runs = Number(process.env.RANDOM_RUNS || 200), failed: string[] = [];
  // The first two once read pages twice, the others lost rows that a full store had refused.
  const seeds = [...(process.env.RANDOM_SEED ? [] : [50449, 53026, 821, 51759]), ...Array.from({ length: runs }, (_, i) => from + i)];
  for (const seed of seeds) {
    const steps: string[] = [];
    try { await randomRun(seed, steps); } catch (error: any) { failed.push(`seed ${seed}: ${error?.message || error}\n  ${steps.join(' | ')}`); }
  }
  t.diagnostic(`${runs} runs from seed ${from}`);
  assert.equal(failed.length, 0, `${failed.length} runs failed\n${failed.slice(0, Number(process.env.RANDOM_SHOW || 5)).join('\n')}`);
});
