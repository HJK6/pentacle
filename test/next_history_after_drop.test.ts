import test, { type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { ChatStoreController } from '../renderer/src/chat_store_controller';

const require = createRequire(import.meta.url);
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
type Read = { id: string; limit: number; before: number | null; rows: number; bytes: number };

// The daemon's saved rows, the real Web server client, the real store and the page's history between them.
async function open(t: TestContext, count: number, { chats = [CHAT], primary = null as any, inUse = undefined as any } = {}) {
  let now = Date.UTC(2026, 8, 28, 12), generation = 'one', open = 0, most = 0;
  const clock = Date.now;
  Date.now = () => now;
  t.after(() => { Date.now = clock; });
  const saved: Record<string, Row[]> = Object.fromEntries(chats.map(id => [id, Array.from({ length: count }, (_, i) => row(id, i + 1))]));
  const reads: Read[] = [], labels: Read[] = [], timers: { at: number; fn: () => void }[] = [], origins: unknown[] = [];
  const answers: { hold: ((asked: Read) => boolean) | null; edit: ((frame: any, asked: any) => any) | null } = { hold: null, edit: null };
  const held: (() => void)[] = [];
  const store = new ChatStoreController();
  const client = new (Object.getPrototypeOf(shared).constructor)();
  t.after(() => client.destroy());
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
    if (!args.originsOnly) open--;
    Object.assign(read, { rows: reply.received ?? 0, bytes: sent + Buffer.byteLength(JSON.stringify(reply)) });
    return structuredClone(reply);
  } };
  const replace = store.replaceThreadOrigins?.bind(store);
  store.replaceThreadOrigins = (id: string, page: any) => { origins.push(page && page.length); return replace(id, page); };
  const history = createChatHistory({ store, cc, onChange() {}, logger: { warn() {}, info() {} }, inUse,
    primary: () => primary && store.getState().sessions.find(session => session.stream_id === primary),
    setTimer: (fn: () => void, ms: number) => { timers.push({ at: now + ms, fn }); } });
  const s = { store, client, saved, reads, labels, origins, timers, history, answers, held,
    get most() { return most; },
    seqs: (id = CHAT) => (store.getState().eventBucketsByStream?.[id]?.events || []).map(event => Number(event.correlatedDaemonSeq ?? event.daemon_seq)),
    missing: (from: number, id = CHAT) => saved[id].filter(event => event.daemon_seq >= from && !s.seqs(id).includes(event.daemon_seq)).map(event => event.daemon_seq),
    save(missed: number, id = CHAT, fields = {}) { const last = saved[id].at(-1)?.daemon_seq ?? 0; for (let i = 1; i <= missed; i++) saved[id].push(row(id, last + i, fields)); },
    live(id = CHAT) { s.save(1, id); store.applyFrame({ type: 'chat.event', event: structuredClone(saved[id].at(-1)) }); },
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

for (const [what, change] of Object.entries({
  kind: (event: Row) => { event.kind = 'SYSTEM'; }, 'message id': (event: Row) => { event.message_id = `other-${event.daemon_seq}`; } })) {
  test(`a row with a held sequence but another ${what} is not a known row`, async t => {
    const s = await open(t, 100);
    s.saved[CHAT].slice(-16).forEach(change);
    await s.drop(0);
    assert.deepEqual(shape(s.reads), [[16, null, 16], [64, 85, 64]]);
  });
}

test('a new session generation reads the ordinary newest page, whether the list or only the answer says so', async t => {
  const s = await open(t, 100);
  s.lose(); s.renew(); await s.back();
  assert.deepEqual(shape(s.reads), [[16, null, 16], [64, null, 64]]);
  await s.drop(0);
  assert.deepEqual(shape(s.reads), [[16, null, 16]], 'the new generation is the known one now');
});

test('an answer without row identities, from an older Web server, reads the ordinary newest page', async t => {
  const s = await open(t, 100), ask = s.client.requestStreamEvents.bind(s.client);
  s.client.requestStreamEvents = async (args: any, deliver: any) => { const { rows, ...reply } = await ask(args, deliver); return reply; };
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

test('a gap longer than the store keeps goes on with Earlier messages from the place it reached', async t => {
  const s = await open(t, 100);
  await s.drop(1500);
  const reached = s.reads.at(-1)!.before! - 64, count = s.reads.length;
  assert.equal(count, 20);
  assert.equal(s.history.hasOlder(CHAT), true);
  await s.wait(MINUTE);
  assert.equal(s.reads.length, count, 'it does not go on by itself');
  await s.history.loadOlder(CHAT, () => true);
  assert.deepEqual(shape(s.reads).at(-1), [64, reached, 64]);
});

test('drops in the middle of a walk keep the gap open and what was read known', async t => {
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
  assert.deepEqual(s.reads.map(read => read.before), [null, 315, 221, 157], 'the part already read is skipped');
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
