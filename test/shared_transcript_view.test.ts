// Phase 4 (public_behavior_contract) shared-core transcript VIEW tests.
//
// Feeds representative RAW daemon frames into the renderer store controller,
// then renders a stream via the NEW shared-core view (renderer/src/
// shared_transcript_view.ts) into a jsdom container and asserts the produced
// DOM per displayRule. Proves XSS escaping and multi-slot routing.
//
// Run via `npm run test:chat-view`, which esbuild-bundles this TS to a temp CJS
// file (resolving the bare 'pentacle-chat-core' specifier like the renderer
// bundle does) and runs it under `node --test`. jsdom is a devDependency.

import test from 'node:test';
import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { basename } from 'node:path';
import { Readable } from 'node:stream';
import { JSDOM } from 'jsdom';
import { buildWebTranscriptDisplayBody } from 'pentacle-chat-core';
import answerWire from '../pentacle-chat-core/tests/fixtures/trusted_notification_answer_wire.json';
import { createLocalFileRoute, readDisplayedEvent, ROUTE } from '../server/local_file_routes.js';

import { ChatStoreController } from '../renderer/src/chat_store_controller';
import {
  renderStreamTranscript,
  renderTranscriptTimelineHtml,
  renderTranscriptItemHtml,
  replaceTranscriptHtml,
  mountSlotTranscript,
  type ViewChrome,
} from '../renderer/src/shared_transcript_view';

const CHROME: ViewChrome = {
  header: '#102a4a',
  accent: '#4da3ff',
  surface: '#0c1827',
  border: '#2f6ca5',
  title: 'hostc',
};

function makeEvent(over: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    daemon_seq: 1,
    host: 'hostc',
    provider: 'codex',
    session_id: 'sess-1',
    session_name: 'codex-hostc-1',
    stream_id: 'hostc:codex-hostc-1',
    timestamp: '2026-05-25T12:00:00.000Z',
    kind: 'ASSIST',
    text: 'hello from the model',
    ...over,
  };
}

function makeSession(over: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    stream_id: 'hostc:codex-hostc-1',
    host: 'hostc',
    provider: 'codex',
    session_name: 'codex-hostc-1',
    display_name: 'codex-hostc-1',
    last_event_at: '2026-05-25T12:00:00.000Z',
    last_text: '',
    last_kind: 'ASSIST',
    draft: '',
    pending: false,
    working: false,
    online: true,
    ...over,
  };
}

const STREAM = 'hostc:codex-hostc-1';

test('phone-only view renders authenticated records in the matching chat without controls', () => {
  const record = { notification_id: 'notice', producer: 'agent_question.v1', state: 'open', question: {
    question_id: 'request', producer_stream_id: STREAM, state: 'open', response_mode: 'single_choice', options: [{ label: 'Don’t show', value: 'not_shown' }],
    card: { v: 1, kind: 'input', subkind: 'secret_view', secret_view: {
      store: 'ssm', name: '/example/name', asker_stream_id: STREAM, asker_generation: 'generation',
      asker_display_name: 'Agent', created_at: 1000, expires_at: 1600,
    } },
  } };
  const detail = { streamId: STREAM, sessionGeneration: 'generation', transcriptItems: [] } as never;
  const render = (source: unknown, threadId?: string) => {
    const dom = new JSDOM(renderTranscriptTimelineHtml(detail, CHROME, { secretViewQuestions: [source], threadId }));
    return dom.window.document;
  };
  for (const [state, answer, expected] of [
    ['open', null, 'Open Pentacle on your phone to see it.'],
    ['answered', { text: 'Shown' }, 'Shown on your phone'],
    ['answered', { selections: ['not_shown'] }, 'Not shown'],
    ['answered', { text: 'Failed' }, 'Could not get this secret. Nothing was shown.'],
    ['expired', null, 'Expired'],
  ] as const) {
    const doc = render({ ...record, state: state === 'open' ? 'open' : state, question: { ...record.question, state, answer } });
    const card = doc.querySelector('.slot-chat-secret-view');
    assert.equal(card?.querySelector('code')?.textContent, '/example/name');
    assert.equal(card?.querySelector('[data-view-status]')?.textContent, expected);
    assert.equal(card?.querySelector('button, input, textarea, a'), null);
  }
  const longest = ('/' + 'z'.repeat(128)).repeat(10);
  const card = record.question.card;
  const longDoc = render({ ...record, question: { ...record.question,
    card: { ...card, secret_view: { ...card.secret_view, name: longest } } } });
  assert.equal(longDoc.querySelector('.slot-chat-secret-view code')?.textContent, longest);
  assert.equal(longDoc.querySelector('.slot-chat-secret-view a'), null);
  assert.equal(render({ ...record, producer: 'untrusted' }).querySelector('.slot-chat-secret-view'), null);
  assert.equal(render(JSON.stringify(record)).querySelector('.slot-chat-secret-view'), null);
  assert.equal(render({ ...record, question: { ...record.question, producer_stream_id: 'other:agent' } }).querySelector('.slot-chat-secret-view'), null);
  const threadRecord = { ...record, question: { ...record.question, origin_thread_id: 'thread-1' } };
  assert.equal(render(threadRecord).querySelector('.slot-chat-secret-view'), null);
  assert.equal(render(threadRecord, 'thread-2').querySelector('.slot-chat-secret-view'), null);
  assert.ok(render(threadRecord, 'thread-1').querySelector('.slot-chat-secret-view'));
  const homeRecord = { ...threadRecord, surfaced_to_stream_id: 'host:home', question: { ...threadRecord.question, assistant_home: true } };
  const homeDetail = { streamId: 'host:home', transcriptItems: [] } as never;
  assert.match(renderTranscriptTimelineHtml(homeDetail, CHROME, { secretViewQuestions: [homeRecord] }), /slot-chat-secret-view/);
  assert.doesNotMatch(renderTranscriptTimelineHtml(homeDetail, CHROME, { secretViewQuestions: [{ ...homeRecord, surfaced_to_stream_id: 'host:other' }] }), /slot-chat-secret-view/);
});

function newDom() {
  const dom = new JSDOM('<!doctype html><html><body><div id="c"></div></body></html>');
  return { dom, container: dom.window.document.getElementById('c') as unknown as HTMLElement };
}

// A controller seeded so the stream resolves, with the given events applied.
function controllerWithEvents(events: Record<string, unknown>[], sessionOver: Record<string, unknown> = {}) {
  const controller = new ChatStoreController();
  controller.applyFrame({ type: 'snapshot', events: [], sessions: [makeSession(sessionOver)], drafts: {} });
  for (const ev of events) controller.applyFrame({ type: 'chat.event', event: ev });
  return controller;
}

async function withDisplayedLocalFileRoute(
  t: import('node:test').TestContext,
  eventOrEvents: Record<string, unknown> | Record<string, unknown>[],
  generation: string,
  run: (context: { base: string; readerCalls: { hostId: string; filePath: string }[] }) => Promise<void>,
) {
  const events = Array.isArray(eventOrEvents) ? eventOrEvents : [eventOrEvents];
  const readerCalls: { hostId: string; filePath: string }[] = [];
  const route = createLocalFileRoute({
    CONFIG: { chatStream: { localHost: 'hostc' } },
    authorize: () => true,
    chatStreamClient: {
      requestStreamEventsRaw: async () => ({
        type: 'request_stream_events.ok', stream_id: STREAM, session_generation: generation,
        events,
      }),
    },
    openReader: async (_config: unknown, hostId: string, filePath: string) => {
      readerCalls.push({ hostId, filePath });
      const bytes = Buffer.from(`host,path,value\n${hostId},${filePath},distinct-fixture\n`);
      return {
        basename: basename(filePath),
        size: bytes.length,
        stream: Readable.from([bytes]),
        close: async () => {},
      };
    },
  });
  const server = createServer((req, res) => {
    const pathname = new URL(req.url || '/', 'http://127.0.0.1').pathname;
    if (!route.handle(req, res, pathname)) res.writeHead(404).end();
  });
  await new Promise<void>(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(() => new Promise<void>(resolve => {
    server.closeAllConnections();
    server.close(() => resolve());
  }));
  const address = server.address();
  assert.ok(address && typeof address !== 'string');
  await run({ base: `http://127.0.0.1:${address.port}`, readerCalls });
}

function targetFromLocalFileAnchor(anchor: HTMLAnchorElement, baseUrl: string): string {
  return new URL(anchor.getAttribute('href') || '', baseUrl).searchParams.get('target') || '';
}

function directFileRouteUrl(base: string, target: string, generation: string, seq: number): string {
  const query = new URLSearchParams({ stream_id: STREAM, generation, seq: String(seq), target });
  return `${base}${ROUTE}?${query.toString()}`;
}

async function renderAssistantEventToDom(text: string, generation: string, sequence: number, container: HTMLElement) {
  const event = makeEvent({ daemon_seq: sequence, kind: 'ASSIST_TEXT', text });
  renderEventListToDom([event], generation, container);
  return event;
}

function renderEventListToDom(events: Record<string, unknown>[], generation: string, container: HTMLElement) {
  const controller = controllerWithEvents(events, {
    session_generation: generation,
    last_kind: String(events[events.length - 1]?.kind || 'ASSIST'),
    last_text: String(events[events.length - 1]?.text || ''),
  });
  renderStreamTranscript(STREAM, container, { store: controller as never, chrome: CHROME });
}

async function withBrowserWindow<T>(dom: JSDOM, run: () => Promise<T> | T): Promise<T> {
  const previousWindow = Object.getOwnPropertyDescriptor(globalThis, 'window');
  Object.defineProperty(globalThis, 'window', { configurable: true, value: dom.window });
  try { return await run(); }
  finally {
    if (previousWindow) Object.defineProperty(globalThis, 'window', previousWindow);
    else delete (globalThis as Record<string, unknown>).window;
    dom.window.close();
  }
}

for (const kind of ['ASSIST', 'USER']) {
  test(kind + ' fenced code arrives as literal, copyable text through the live transcript', () => {
    const code = '  <script>sample()</script>\n\n  Working (3s)\n  <b>text & text</b>';
    const text = ['Example', '```html', code, '```', 'Another', '```', 'x = 2', '```'].join('\n');
    const controller = controllerWithEvents([makeEvent({ kind, text })]);
    const { container } = newDom();
    renderStreamTranscript(STREAM, container, { store: controller as never, chrome: CHROME });
    const blocks = container.querySelectorAll('pre.slot-chat-md-code code');
    assert.deepEqual(Array.from(blocks, block => block.textContent), [code, 'x = 2']);
    assert.equal(container.querySelector('.slot-chat-code-copy')?.getAttribute('data-copy-text'), code);
    assert.equal(container.querySelector('script, pre b'), null);
  });
}

test('bubble:user renders an escaped user bubble (XSS payload neutralized)', () => {
  const xss = '<script>alert("pwn")</script> & <img src=x onerror=alert(1)>';
  const controller = controllerWithEvents([
    makeEvent({ daemon_seq: 10, kind: 'USER', text: xss }),
  ]);
  const { container } = newDom();
  renderStreamTranscript(STREAM, container, { store: controller as never, chrome: CHROME });

  const bubble = container.querySelector('.slot-chat-row.is-user .slot-chat-user-bubble');
  assert.ok(bubble, 'user bubble rendered with slot-chat-user-bubble class');
  // No live <script> / <img> element was injected.
  assert.equal(container.querySelector('script'), null, 'no <script> element injected');
  assert.equal(container.querySelector('img'), null, 'no <img> element injected');
  // The raw markup contains the escaped entities, not live tags.
  assert.ok(container.innerHTML.includes('&lt;script&gt;'), 'script tag escaped to entities');
  assert.ok(container.innerHTML.includes('onerror=alert(1)'), 'attribute text preserved as escaped text');
  // textContent round-trips the original payload (proves it is TEXT, not DOM).
  assert.equal((bubble as Element).textContent, xss, 'bubble text content equals the original payload verbatim');
});

test('visible TELL file link identity round-trips through raw history', async () => {
  const streamId = STREAM;
  const generation = 'tell-generation-1';
  const sequence = 45;
  const peerBody = [
    'Visible [peer](/tmp/peer.csv) and [external](https://example.test) plus `[inline](/tmp/inline.csv)`',
    '',
    '```md',
    '[fenced](/tmp/fenced.csv)',
    '```',
  ].join('\n');
  const item = {
    id: 'tell-45', timestampLabel: '', label: 'peer:v2-a1', tone: 'agent', provider: 'codex', source: 'peer',
    text: peerBody, kind: 'TELL', isUser: false, eventCase: 'peer-agent-message', displayRule: 'bubble:agent',
    daemonSeq: sequence,
    disclosure: { mode: 'collapsed-preview', previewText: peerBody, previewTail: '', expandable: true, expandedText: peerBody },
  } as never;
  const detail = {
    streamId, sessionGeneration: generation, title: '', hostTitle: '', providerLabel: '',
    status: 'idle', statusLabel: 'idle', transcriptItems: [item],
  } as never;
  const dom = new JSDOM('<!doctype html><html><body><div id="c"></div></body></html>', { url: 'https://pentacle.test/' });
  const previousWindow = Object.getOwnPropertyDescriptor(globalThis, 'window');
  Object.defineProperty(globalThis, 'window', { configurable: true, value: dom.window });
  try {
    const container = dom.window.document.getElementById('c')!;
    container.innerHTML = renderTranscriptTimelineHtml(detail, CHROME);
    const anchor = container.querySelector<HTMLAnchorElement>('a.is-local-file');
    assert.ok(anchor, 'expanded peer disclosure exposes its local-file action');
    assert.equal(anchor.textContent, 'peer');
    assert.equal(container.querySelectorAll('a.is-local-file').length, 1, 'inline code and fenced code stay inert');
    assert.equal(container.querySelector('a[href*="example.test"]'), null, 'external disclosure links stay inert');
    const route = new URL(anchor.getAttribute('href')!, dom.window.location.href);
    assert.equal(route.searchParams.get('stream_id'), streamId);
    assert.equal(route.searchParams.get('generation'), generation);
    assert.equal(route.searchParams.get('seq'), String(sequence));
    assert.equal(route.searchParams.get('target'), '/tmp/peer.csv');

    const opened = await readDisplayedEvent({ requestStreamEventsRaw: async () => ({
      type: 'request_stream_events.ok', stream_id: streamId, session_generation: generation,
      events: [{ daemon_seq: sequence, kind: 'TELL', text: 'Hidden [outer](/tmp/outer.csv)',
        raw: { sender: 'peer:v2-a1', peer_payload: peerBody, input_provenance: {
          kind: 'peer', verified: true, sender: 'peer:v2-a1', generation: 'peer-generation-1',
        } } }],
    }) }, {
      streamId, generation, seq: sequence, target: String(route.searchParams.get('target')),
    });
    assert.equal(opened.filePath, '/tmp/peer.csv');
    assert.equal(opened.hostId, 'peer');
  } finally {
    if (previousWindow) Object.defineProperty(globalThis, 'window', previousWindow);
    else delete (globalThis as Record<string, unknown>).window;
    dom.window.close();
  }
});

test('ASSIST_TEXT and TELL routes select only visible pipe-table and asterisk anchors', async () => {
  const streamId = STREAM;
  const generation = 'anchor-generation-1';
  const sequence = 46;
  const body = [
    '# [heading](/tmp/heading|path.csv) | heading text',
    '|---|---|---|',
    '- [item](/tmp/list|path.csv) | list text',
    '|---|---|---|',
    '| [split](/tmp/a|b.csv) | [table](/tmp/table.csv) |',
    '|---|---|---|',
    '| [body](/tmp/body.csv) | [row link](/tmp/row.csv) | [third](/tmp/third.csv) |',
    '|---|---|---|',
    '*[earlier](/tmp/a*b.csv)* [intended](/tmp/intended.csv)',
  ].join('\n');
  const dom = new JSDOM('<!doctype html><html><body><div id="c"></div></body></html>', { url: 'https://pentacle.test/' });
  const previousWindow = Object.getOwnPropertyDescriptor(globalThis, 'window');
  Object.defineProperty(globalThis, 'window', { configurable: true, value: dom.window });
  try {
    const assistant = controllerWithEvents([
      makeEvent({ daemon_seq: sequence, kind: 'ASSIST_TEXT', text: body }),
    ], { session_generation: generation });
    const assistantDetail = assistant.selectSessionDetail(streamId) as never;

    const peerStream = 'source-host:v2-peer0001';
    const tellItem = {
      id: 'tell-46', timestampLabel: '', label: peerStream, tone: 'agent', provider: 'codex', source: 'peer',
      text: body, kind: 'TELL', isUser: false, eventCase: 'peer-agent-message', displayRule: 'bubble:agent',
      daemonSeq: sequence,
      disclosure: { mode: 'collapsed-preview', previewText: body, previewTail: '', expandable: true, expandedText: body },
    } as never;
    const tellDetail = {
      streamId, sessionGeneration: generation, title: '', hostTitle: '', providerLabel: '',
      status: 'idle', statusLabel: 'idle', transcriptItems: [tellItem],
    } as never;
    const cases = [
      { kind: 'ASSIST_TEXT', detail: assistantDetail, event: { kind: 'ASSIST_TEXT', text: body }, hostId: 'hostc' },
      { kind: 'TELL', detail: tellDetail, event: { kind: 'TELL', text: 'hidden', raw: {
        sender: peerStream, peer_payload: body,
        input_provenance: { kind: 'peer', verified: true, sender: peerStream, generation: 'peer-generation-1' },
      } }, hostId: 'source-host' },
    ];

    for (const item of cases) {
      const container = dom.window.document.getElementById('c')!;
      container.innerHTML = renderTranscriptTimelineHtml(item.detail, CHROME);
      const anchors = Array.from(container.querySelectorAll('a.is-local-file')) as HTMLAnchorElement[];
      const targets = anchors.map(anchor => new URL(anchor.href).searchParams.get('target'));
      assert.deepEqual(targets, [
        '/tmp/heading|path.csv', '/tmp/list|path.csv', '/tmp/table.csv', '/tmp/body.csv', '/tmp/row.csv', '/tmp/third.csv', '/tmp/intended.csv',
      ], `${item.kind} DOM anchor set`);
      const history = { requestStreamEventsRaw: async () => ({
        type: 'request_stream_events.ok', stream_id: streamId, session_generation: generation,
        events: [{ daemon_seq: sequence, ...item.event }],
      }) };
      for (const target of targets) {
        const opened = await readDisplayedEvent(history, { streamId, generation, seq: sequence, target: String(target) });
        assert.equal(opened.filePath, target);
        assert.equal(opened.hostId, item.hostId);
      }
      await assert.rejects(readDisplayedEvent(history, {
        streamId, generation, seq: sequence, target: '/tmp/a*b.csv',
      }), error => error.status === 404);
      await assert.rejects(readDisplayedEvent(history, {
        streamId, generation, seq: sequence, target: '/tmp/a|b.csv',
      }), error => error.status === 404);
    }
  } finally {
    if (previousWindow) Object.defineProperty(globalThis, 'window', previousWindow);
    else delete (globalThis as Record<string, unknown>).window;
    dom.window.close();
  }
});

test('ASSIST and ASSIST_TEXT exact displayed hrefs open matching destinations only', async t => {
  const generation = 'assistant-prose-generation';
  const text = 'Open [same](/tmp/first.csv) and [same](/tmp/second.csv), plus [spaced](</tmp/a review.csv>). Plain /tmp/prose-only.csv.';
  const dom = new JSDOM('<!doctype html><html><body><div id="c"></div></body></html>', { url: 'https://pentacle.test/' });
  await withBrowserWindow(dom, async () => {
    for (const [index, kind] of ['ASSIST', 'ASSIST_TEXT'].entries()) {
      const sequence = 60 + index;
      const event = makeEvent({ daemon_seq: sequence, kind, text });
      await withDisplayedLocalFileRoute(t, event, generation, async ({ base, readerCalls }) => {
        const container = dom.window.document.getElementById('c')!;
        renderEventListToDom([event], generation, container);
        const anchors = Array.from(container.querySelectorAll('a.is-local-file')) as HTMLAnchorElement[];
        assert.deepEqual(anchors.map(anchor => targetFromLocalFileAnchor(anchor, dom.window.location.href)), [
          '/tmp/first.csv', '/tmp/second.csv', '/tmp/a%20review.csv',
        ], `${kind} rendered set`);

        for (const anchor of anchors) {
          const link = new URL(anchor.href);
          const response = await fetch(`${base}${link.pathname}${link.search}`);
          assert.equal(response.status, 200);
          const target = link.searchParams.get('target')!;
          const expectedPath = target === '/tmp/a%20review.csv' ? '/tmp/a review.csv' : target;
          assert.match(await response.text(), new RegExp(expectedPath.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')));
        }
        assert.deepEqual(readerCalls, [
          { hostId: 'hostc', filePath: '/tmp/first.csv' },
          { hostId: 'hostc', filePath: '/tmp/second.csv' },
          { hostId: 'hostc', filePath: '/tmp/a review.csv' },
        ]);

        const absentBefore = readerCalls.length;
        const proseOnly = await fetch(directFileRouteUrl(base, '/tmp/prose-only.csv', generation, sequence));
        assert.equal(proseOnly.status, 404);
        const equivalentSpelling = await fetch(directFileRouteUrl(base, '/tmp/a review.csv', generation, sequence));
        assert.equal(equivalentSpelling.status, 404, 'same resolved path with a byte-different target is not the displayed href');
        assert.equal(readerCalls.length, absentBefore, 'unmatched targets stop before the reader');
      });
    }
  });
});

test('grouped TELL rows use each expanded peer payload and verified producer for the same path', async t => {
  const generation = 'grouped-tell-generation';
  const filename = '/tmp/same.csv';
  const firstSender = 'host-a:v2-peer0001';
  const secondSender = 'host-b:v2-peer0002';
  const first = makeEvent({ daemon_seq: 70, kind: 'TELL', text: 'Envelope [outer](/tmp/outer-only.csv) is not the display body.', raw: {
    sender: firstSender, peer_payload: `Visible [first](${filename})`, input_provenance: {
      kind: 'peer', verified: true, sender: firstSender, generation: 'peer-generation-a',
    },
  } });
  const second = makeEvent({ daemon_seq: 71, kind: 'TELL', text: `[fallback](${filename})`, raw: {
    sender: secondSender, input_provenance: {
      kind: 'peer', verified: true, sender: secondSender, generation: 'peer-generation-b',
    },
  } });
  const dom = new JSDOM('<!doctype html><html><body><div id="c"></div></body></html>', { url: 'https://pentacle.test/' });
  await withBrowserWindow(dom, async () => {
    await withDisplayedLocalFileRoute(t, [first, second], generation, async ({ base, readerCalls }) => {
      const container = dom.window.document.getElementById('c')!;
      renderEventListToDom([first, second], generation, container);
      const anchors = Array.from(container.querySelectorAll('a.is-local-file')) as HTMLAnchorElement[];
      assert.deepEqual(anchors.map(anchor => targetFromLocalFileAnchor(anchor, dom.window.location.href)), [filename, filename]);

      for (const [index, anchor] of anchors.entries()) {
        const link = new URL(anchor.href);
        assert.equal(link.searchParams.get('seq'), String(70 + index));
        const response = await fetch(`${base}${link.pathname}${link.search}`);
        assert.equal(response.status, 200);
        assert.match(await response.text(), index === 0 ? /host-a/ : /host-b/);
      }
      const beforeOuterProbe = readerCalls.length;
      const outerOnly = await fetch(directFileRouteUrl(base, '/tmp/outer-only.csv', generation, 70));
      assert.equal(outerOnly.status, 404, 'TELL envelope links are not shown in the expanded peer payload');
      assert.equal(readerCalls.length, beforeOuterProbe);
      assert.deepEqual(readerCalls, [
        { hostId: 'host-a', filePath: filename },
        { hostId: 'host-b', filePath: filename },
      ]);
    });
  });
});

test('literal is-local-file text in a TELL is not a file action', async t => {
  const generation = 'tell-literal-generation';
  const sequence = 72;
  const body = 'The class string is-local-file is just text.\n\nAn external [reference](https://example.test/file.csv) stays inert.';
  const sender = 'source-host:v2-peer0003';
  const event = makeEvent({ daemon_seq: sequence, kind: 'TELL', text: 'outer envelope', raw: {
    sender, peer_payload: body, input_provenance: {
      kind: 'peer', verified: true, sender, generation: 'peer-generation-c',
    },
  } });
  const dom = new JSDOM('<!doctype html><html><body><div id="c"></div></body></html>', { url: 'https://pentacle.test/' });
  await withBrowserWindow(dom, async () => {
    await withDisplayedLocalFileRoute(t, event, generation, async ({ base, readerCalls }) => {
      const container = dom.window.document.getElementById('c')!;
      renderEventListToDom([event], generation, container);
      assert.equal(container.querySelectorAll('a.is-local-file').length, 0);
      assert.equal(container.querySelector('.slot-chat-peer-markdown'), null);
      assert.equal(container.querySelector('a[href*="example.test"]'), null);

      const absent = await fetch(directFileRouteUrl(base, '/tmp/unlinked.csv', generation, sequence));
      assert.equal(absent.status, 404);
      assert.deepEqual(readerCalls, []);
    });
  });
});

test('standalone asterisk filename opens as its literal displayed target for assistant and TELL', async t => {
  const generation = 'asterisk-standalone-generation';
  const filename = '/tmp/a*b.csv';
  const dom = new JSDOM('<!doctype html><html><body><div id="c"></div></body></html>', { url: 'https://pentacle.test/' });
  await withBrowserWindow(dom, async () => {
    for (const [index, kind] of ['ASSIST_TEXT', 'TELL'].entries()) {
      const sequence = 73 + index;
      const sender = 'source-host:v2-peer0004';
      const body = `[standalone](${filename})`;
      const event = makeEvent({ daemon_seq: sequence, kind, text: kind === 'TELL' ? 'envelope fallback' : body,
        ...(kind === 'TELL' ? { raw: { sender, peer_payload: body, input_provenance: {
          kind: 'peer', verified: true, sender, generation: 'peer-generation-d',
        } } } : {}) });
      await withDisplayedLocalFileRoute(t, event, generation, async ({ base, readerCalls }) => {
        const container = dom.window.document.getElementById('c')!;
        renderEventListToDom([event], generation, container);
        const anchors = Array.from(container.querySelectorAll('a.is-local-file')) as HTMLAnchorElement[];
        assert.deepEqual(anchors.map(anchor => targetFromLocalFileAnchor(anchor, dom.window.location.href)), [filename]);
        const link = new URL(anchors[0].href);
        const response = await fetch(`${base}${link.pathname}${link.search}`);
        assert.equal(response.status, 200);
        assert.deepEqual(readerCalls, [{ hostId: kind === 'TELL' ? 'source-host' : 'hostc', filePath: filename }]);
      });
    }
  });
});

test('compact operator answer shares the empty timeline action set with the file route', async t => {
  const generation = 'answer-generation';
  const target = '/fixture/report.csv';
  const event = makeEvent({ kind: 'ASSIST_TEXT', text: `Operator answered: [report](${target})` });
  const dom = new JSDOM('<main></main>', { url: 'https://pentacle.test/' });
  await withBrowserWindow(dom, async () => {
    const container = dom.window.document.querySelector('main')!;
    renderEventListToDom([event], generation, container);
    assert.ok(container.querySelector('.slot-chat-v3-answers'));
    assert.equal(container.querySelectorAll('a.is-local-file').length, 0);
    const display = buildWebTranscriptDisplayBody({
      kind: 'ASSIST_TEXT', text: String(event.text), displayRule: 'bubble:assistant', tone: 'assistant',
    });
    assert.deepEqual(display.localFileActions, [], 'the projected answer has the same actions as the DOM');
    await withDisplayedLocalFileRoute(t, event, generation, async ({ base, readerCalls }) => {
      const response = await fetch(directFileRouteUrl(base, target, generation, 1));
      assert.equal(response.status, 404);
      assert.deepEqual(readerCalls, []);
    });
  });
});

test('peer grouping respects the compact answer presentation of each typed TELL payload', async () => {
  const generation = 'mixed-peer-generation';
  const sender = 'source-host:v2-peer0001';
  const events = ['First [report](/fixture/one.csv)', 'Operator answered: yes', 'Last [report](/fixture/two.csv)']
    .map((payload, index) => makeEvent({ daemon_seq: index + 1, kind: 'TELL', text: 'Outer envelope', raw: {
      sender, peer_payload: payload, input_provenance: { kind: 'peer', verified: true, sender, generation },
    } }));
  const dom = new JSDOM('<main></main>', { url: 'https://pentacle.test/' });
  await withBrowserWindow(dom, async () => {
    const container = dom.window.document.querySelector('main')!;
    renderEventListToDom(events, generation, container);
    assert.equal(container.querySelectorAll('.slot-chat-v3-subagent').length, 2);
    assert.equal(container.querySelectorAll('.slot-chat-v3-answers').length, 1);
    assert.deepEqual(Array.from(container.querySelectorAll<HTMLAnchorElement>('a.is-local-file'),
      link => targetFromLocalFileAnchor(link, link.href)), ['/fixture/one.csv', '/fixture/two.csv']);
  });
});

test('fenced assistant examples survive blank lines and only prose opens original bytes', async t => {
  const generation = 'fence-generation';
  const target = '/fixture/report.csv';
  const sample = '/fixture/example.csv';
  const fence = ['```md', 'one', '', 'Read', `[example](${sample})`, '```'];
  const event = makeEvent({ kind: 'ASSIST_TEXT', raw: { source: 'structured' }, text: ['Example', '', ...fence, '', `Open [report](${target})`].join('\n') });
  const dom = new JSDOM('<main></main>', { url: 'https://pentacle.test/' });
  await withBrowserWindow(dom, async () => {
    const container = dom.window.document.querySelector('main')!;
    renderEventListToDom([event], generation, container);
    const links = Array.from(container.querySelectorAll<HTMLAnchorElement>('a.is-local-file'));
    assert.deepEqual(links.map(link => targetFromLocalFileAnchor(link, link.href)), [target]);
    assert.equal(container.querySelector('pre code')?.textContent, fence.slice(1, -1).join('\n'));
    await withDisplayedLocalFileRoute(t, event, generation, async ({ base, readerCalls }) => {
      const unavailable = await fetch(directFileRouteUrl(base, sample, generation, 1));
      assert.equal(unavailable.status, 404);
      assert.deepEqual(readerCalls, []);
      const link = new URL(links[0].href);
      const preview = await fetch(base + link.pathname + link.search);
      assert.equal(preview.status, 200);
      const previewDom = new JSDOM(await preview.text(), { url: base });
      try {
        assert.match(previewDom.window.document.querySelector('table')?.textContent || '', /distinct-fixture/);
        const download = await fetch(previewDom.window.document.querySelector<HTMLAnchorElement>('a[download]')!.href);
        assert.equal(download.status, 200);
        assert.deepEqual(Buffer.from(await download.arrayBuffer()), Buffer.from(`host,path,value\nhostc,${target},distinct-fixture\n`));
        assert.deepEqual(readerCalls, Array.from({ length: 2 }, () => ({ hostId: 'hostc', filePath: target })));
      } finally {
        previewDom.window.close();
      }
    });
  });
});

test('OTHER fallback keeps ordinary HTTPS navigation without a file reader action', async t => {
  const generation = 'other-generation';
  const target = '/fixture/report.csv';
  const href = 'https://example.test/report';
  const event = makeEvent({ kind: 'OTHER', text: `Use [site](${href}) or [report](${target})` });
  const dom = new JSDOM('<main></main>', { url: 'https://pentacle.test/' });
  await withBrowserWindow(dom, async () => {
    const container = dom.window.document.querySelector('main')!;
    renderEventListToDom([event], generation, container);
    assert.equal(container.querySelector<HTMLAnchorElement>('a')?.href, href);
    assert.equal(container.querySelectorAll('a.is-local-file').length, 0);
    await withDisplayedLocalFileRoute(t, event, generation, async ({ base, readerCalls }) => {
      const response = await fetch(directFileRouteUrl(base, target, generation, 1));
      assert.equal(response.status, 404);
      assert.deepEqual(readerCalls, []);
    });
  });
});

test('a command card keeps the visible report anchor openable and its escaped output inert', async t => {
  const generation = 'card-generation-command';
  const sequence = 47;
  const reportTarget = '/tmp/synthetic-report.csv';
  const outputTarget = '/tmp/synthetic-output.csv';
  const text = `Ran demo\n[output](${outputTarget})\n\nOpen [report](${reportTarget})`;
  const event = makeEvent({ daemon_seq: sequence, kind: 'ASSIST_TEXT', text });
  const dom = new JSDOM('<!doctype html><html><body><div id="c"></div></body></html>', { url: 'https://pentacle.test/' });
  const previousWindow = Object.getOwnPropertyDescriptor(globalThis, 'window');
  Object.defineProperty(globalThis, 'window', { configurable: true, value: dom.window });
  try {
    await withDisplayedLocalFileRoute(t, event, generation, async ({ base, readerCalls }) => {
      const container = dom.window.document.getElementById('c')!;
      await renderAssistantEventToDom(text, generation, sequence, container);
      const anchors = Array.from(container.querySelectorAll('a.is-local-file')) as HTMLAnchorElement[];
      assert.deepEqual(anchors.map(anchor => targetFromLocalFileAnchor(anchor, dom.window.location.href)), [reportTarget]);

      const hiddenOutput = await fetch(directFileRouteUrl(base, outputTarget, generation, sequence));
      assert.equal(hiddenOutput.status, 404, 'command output is escaped text and must not invoke the reader');
      assert.equal(readerCalls.length, 0);

      const reportUrl = new URL(anchors[0].getAttribute('href')!, dom.window.location.href);
      const report = await fetch(`${base}${reportUrl.pathname}${reportUrl.search}`);
      assert.equal(report.status, 200, 'the file action actually displayed after the command card remains openable');
      assert.match(await report.text(), /synthetic-report\.csv/);
      assert.deepEqual(readerCalls, [{ hostId: 'hostc', filePath: reportTarget }]);
    });
  } finally {
    if (previousWindow) Object.defineProperty(globalThis, 'window', previousWindow);
    else delete (globalThis as Record<string, unknown>).window;
    dom.window.close();
  }
});

test('an edit card leaves its escaped details inert while keeping the visible report openable', async t => {
  const generation = 'card-generation-edit';
  const sequence = 48;
  const reportTarget = '/tmp/synthetic-report.csv';
  const detailTarget = '/tmp/synthetic-detail.csv';
  const text = `Created report\n[detail](${detailTarget})\n\nOpen [report](${reportTarget})`;
  const event = makeEvent({ daemon_seq: sequence, kind: 'ASSIST_TEXT', text });
  const dom = new JSDOM('<!doctype html><html><body><div id="c"></div></body></html>', { url: 'https://pentacle.test/' });
  const previousWindow = Object.getOwnPropertyDescriptor(globalThis, 'window');
  Object.defineProperty(globalThis, 'window', { configurable: true, value: dom.window });
  try {
    await withDisplayedLocalFileRoute(t, event, generation, async ({ base, readerCalls }) => {
      const container = dom.window.document.getElementById('c')!;
      await renderAssistantEventToDom(text, generation, sequence, container);
      const anchors = Array.from(container.querySelectorAll('a.is-local-file')) as HTMLAnchorElement[];
      assert.deepEqual(anchors.map(anchor => targetFromLocalFileAnchor(anchor, dom.window.location.href)), [reportTarget]);

      const reportUrl = new URL(anchors[0].getAttribute('href')!, dom.window.location.href);
      const report = await fetch(`${base}${reportUrl.pathname}${reportUrl.search}`);
      assert.equal(report.status, 200);
      assert.match(await report.text(), /synthetic-report\.csv/);
      assert.deepEqual(readerCalls, [{ hostId: 'hostc', filePath: reportTarget }]);

      const hiddenDetail = await fetch(directFileRouteUrl(base, detailTarget, generation, sequence));
      assert.equal(hiddenDetail.status, 404, 'expanded edit details use code rendering and must not invoke the reader');
      assert.deepEqual(readerCalls, [{ hostId: 'hostc', filePath: reportTarget }]);
    });
  } finally {
    if (previousWindow) Object.defineProperty(globalThis, 'window', previousWindow);
    else delete (globalThis as Record<string, unknown>).window;
    dom.window.close();
  }
});

test('command and edit cards keep only report Markdown from their text blocks openable', async t => {
  const cases = [
    {
      name: 'report before command',
      text: 'Open [report](/tmp/report.csv)\n\nRan demo\n[output](/tmp/output.csv)',
      visible: ['/tmp/report.csv'], absent: ['/tmp/output.csv'],
    },
    {
      name: 'command alone',
      text: 'Ran demo\n[output](/tmp/output.csv)',
      visible: [], absent: ['/tmp/output.csv'],
    },
    {
      name: 'report before edit',
      text: 'Open [report](/tmp/report.csv)\n\nCreated report\n[detail](/tmp/detail.csv)',
      visible: ['/tmp/report.csv'], absent: ['/tmp/detail.csv'],
    },
    {
      name: 'edit alone',
      text: 'Created report\n[detail](/tmp/detail.csv)',
      visible: [], absent: ['/tmp/detail.csv'],
    },
    {
      name: 'report between command and edit',
      text: 'Ran demo\n[output](/tmp/output.csv)\n\nOpen [report](/tmp/report.csv)\n\nCreated report\n[detail](/tmp/detail.csv)',
      visible: ['/tmp/report.csv'], absent: ['/tmp/output.csv', '/tmp/detail.csv'],
    },
    {
      name: 'edit title metadata and body',
      text: 'Created [title](/tmp/title.csv) (meta [metadata](/tmp/meta.csv))\n[body](/tmp/body.csv)\n\nOpen [report](/tmp/report.csv)',
      visible: ['/tmp/report.csv'], absent: ['/tmp/title.csv', '/tmp/meta.csv', '/tmp/body.csv'],
    },
  ];
  const generation = 'card-order-generation';
  const dom = new JSDOM('<!doctype html><html><body><div id="c"></div></body></html>', { url: 'https://pentacle.test/' });
  await withBrowserWindow(dom, async () => {
    for (const [index, scenario] of cases.entries()) {
      const sequence = 80 + index;
      const event = makeEvent({ daemon_seq: sequence, kind: 'ASSIST_TEXT', text: scenario.text });
      await withDisplayedLocalFileRoute(t, event, generation, async ({ base, readerCalls }) => {
        const container = dom.window.document.getElementById('c')!;
        renderEventListToDom([event], generation, container);
        const anchors = Array.from(container.querySelectorAll('a.is-local-file')) as HTMLAnchorElement[];
        assert.deepEqual(anchors.map(anchor => targetFromLocalFileAnchor(anchor, dom.window.location.href)), scenario.visible, scenario.name);
        for (const anchor of anchors) {
          const link = new URL(anchor.href);
          assert.equal((await fetch(`${base}${link.pathname}${link.search}`)).status, 200, scenario.name);
        }
        const readCount = readerCalls.length;
        for (const target of scenario.absent) {
          assert.equal((await fetch(directFileRouteUrl(base, target, generation, sequence))).status, 404, `${scenario.name}: ${target}`);
        }
        assert.equal(readerCalls.length, readCount, `${scenario.name}: absent card target did not invoke the reader`);
      });
    }
  });
});

// ── B1 (chat_send_turn_lifecycle_batch2): user bubble send-state affordance ──

function userItem(over: Record<string, unknown> = {}) {
  return {
    id: 'u1', timestampLabel: '', label: '', tone: 'user', provider: 'codex', source: '',
    text: 'hello', kind: 'USER', isUser: true, eventCase: 'user-message',
    displayRule: 'bubble:user', optimisticId: 'opt1',
    ...over,
  } as never;
}

test('P6: an untranscribed USER voice-answer row shows its question count until text lands', () => {
  const { container } = newDom();
  for (const text of ['', ' \n\t ']) {
    container.innerHTML = renderTranscriptItemHtml(userItem({ text, pending: true, voiceAnswersItemCount: 3 }), CHROME);
    const count = container.querySelector('[data-voice-answers-count]');
    assert.equal(count?.textContent, 'ANSWERS 3 QUESTIONS');
    assert.equal(count?.getAttribute('role'), 'status');
    assert.equal(container.querySelector('.slot-chat-message-copy'), null, 'placeholder is not copied as a transcript');
  }
  container.innerHTML = renderTranscriptItemHtml(userItem({ text: 'My spoken answers', pending: true, voiceAnswersItemCount: 3 }), CHROME);
  assert.equal(container.querySelector('[data-voice-answers-count]'), null, 'text replaces the pending label even before the pending flag clears');
  assert.equal(container.querySelector('.slot-chat-user-bubble')?.textContent, 'My spoken answers');
  assert.equal(container.querySelector('.slot-chat-message-copy')?.getAttribute('data-copy-text'), 'My spoken answers');
});

test('P6: plain notes and invalid count values never render a voice-answer count', () => {
  const { container } = newDom();
  for (const voiceAnswersItemCount of [undefined, null, 0, -1, 1.5, NaN, Infinity, true, '2', '<img src=x onerror=alert(1)>']) {
    container.innerHTML = renderTranscriptItemHtml(userItem({ text: '', voiceAnswersItemCount }), CHROME);
    assert.equal(container.querySelector('[data-voice-answers-count]'), null, String(voiceAnswersItemCount));
    assert.equal(container.querySelector('img, script, [onerror]'), null);
  }
});

test('P6: dropped USER bindings show the fixed note without a bound count or resend control', () => {
  const { container } = newDom();
  for (const text of ['', 'The questions could not be attached']) {
    container.innerHTML = renderTranscriptItemHtml(userItem({
      text, voiceAnswersItemCount: 2,
      voiceAnswersStatus: { state: 'dropped', reason: '<img src=x onerror=alert(1)>', staleKeys: ['q1'] },
    }), CHROME);
    assert.equal(container.querySelector('[data-voice-answers-status]')?.textContent, "Couldn't attach questions");
    assert.equal(container.querySelector('[data-voice-answers-count]'), null, 'dropped is never presented as bound');
    assert.equal(container.querySelector('[data-question-voice-plain]'), null, 'daemon already posted the plain voice note');
    assert.equal(container.querySelector('img, script, [onerror]'), null);
    if (text) assert.equal(container.querySelector('.slot-chat-user-bubble')?.textContent, text);
  }
});

test('P6: bound bindings, including stale keys, do not show a failure note or change the count', () => {
  const { container } = newDom();
  for (const staleKeys of [[], ['q1'], ['q1', 'q2']]) {
    const item = userItem({ text: '', voiceAnswersItemCount: 2, voiceAnswersStatus: { state: 'bound', staleKeys } });
    const before = JSON.stringify(item);
    container.innerHTML = renderTranscriptItemHtml(item, CHROME);
    assert.equal(container.querySelector('[data-voice-answers-status]'), null);
    assert.equal(container.querySelector('[data-question-voice-plain]'), null);
    assert.equal(container.querySelector('[data-voice-answers-count]')?.textContent, 'ANSWERS 2 QUESTIONS');
    assert.equal(JSON.stringify(item), before, 'rendering leaves status, stale keys and count unchanged');
  }
});

test('P6: an invalid failed binding replaces generic Retry with an explicit plain-voice control', () => {
  const { container } = newDom();
  for (const voiceAnswersStatus of [undefined, { state: 'bound', staleKeys: ['q1'] }, { state: 'dropped', staleKeys: [] }]) {
    const item = userItem({ text: '', sendState: 'failed', voiceAnswersInvalid: true, voiceAnswersItemCount: 2, voiceAnswersStatus });
    const before = JSON.stringify(item);
    container.innerHTML = renderTranscriptItemHtml(item, CHROME);
    assert.equal(container.querySelectorAll('[data-voice-answers-status]').length, 1, 'one refusal note even with a dropped status');
    assert.equal(container.querySelector('[data-voice-answers-status]')?.textContent, "Couldn't attach questions");
    assert.equal(container.querySelector('.slot-chat-send-retry'), null, 'no generic retry of a refused binding');
    assert.equal(container.querySelector('[data-voice-answers-count]'), null);
    const plain = container.querySelector('[data-question-voice-plain]') as HTMLButtonElement | null;
    assert.equal(plain?.textContent, 'Send as plain voice note');
    assert.equal(plain?.getAttribute('type'), 'button');
    assert.equal(plain?.getAttribute('data-optimistic-id'), 'opt1');
    plain?.click();
    assert.equal(JSON.stringify(item), before, 'rendering and an unwired click never mutate the send');
  }
});

test('P6: the plain-voice control escapes its optimistic identity and retains transcript escaping', () => {
  const optimisticId = 'opt" data-injected="yes"><img src=x onerror=alert(1)>';
  const text = '<script>alert("voice")</script> & spoken answer';
  const { container } = newDom();
  container.innerHTML = renderTranscriptItemHtml(userItem({ text, optimisticId, sendState: 'failed', voiceAnswersInvalid: true }), CHROME);
  assert.equal(container.querySelector('[data-question-voice-plain]')?.getAttribute('data-optimistic-id'), optimisticId);
  assert.equal(container.querySelector('.slot-chat-user-bubble')?.textContent, text);
  assert.equal(container.querySelector('script, img, [onerror], [data-injected]'), null);
});

test('P6: an invalid failed binding without optimistic identity has a note but no unusable action', () => {
  const { container } = newDom();
  container.innerHTML = renderTranscriptItemHtml(userItem({ optimisticId: undefined, sendState: 'failed', voiceAnswersInvalid: true }), CHROME);
  assert.equal(container.querySelector('[data-voice-answers-status]')?.textContent, "Couldn't attach questions");
  assert.equal(container.querySelector('[data-question-voice-plain], .slot-chat-send-retry'), null);
});

test('P6: only the exact invalid-and-failed combination changes the existing send affordance', () => {
  const { container } = newDom();
  for (const voiceAnswersInvalid of [undefined, false, 'true', 1]) {
    container.innerHTML = renderTranscriptItemHtml(userItem({ sendState: 'failed', voiceAnswersInvalid }), CHROME);
    assert.equal(container.querySelector('.slot-chat-send-retry')?.textContent, 'Retry');
    assert.equal(container.querySelector('[data-question-voice-plain], [data-voice-answers-status]'), null);
  }
  for (const sendState of [undefined, 'sending', 'queued', 'cancelled', 'indeterminate']) {
    container.innerHTML = renderTranscriptItemHtml(userItem({ sendState, voiceAnswersInvalid: true }), CHROME);
    assert.equal(container.querySelector('[data-question-voice-plain], [data-voice-answers-status]'), null, String(sendState));
    assert.equal(!!container.querySelector('.slot-chat-send-retry'), false);
  }
});

test('P6: voice-answer markup is confined to USER rows', () => {
  const { container } = newDom();
  for (const displayRule of ['bubble:assistant', 'bubble:agent', 'activity:thinking', 'system:compacted']) {
    for (const text of ['', 'Assistant output']) {
      for (const refused of [false, true]) {
        container.innerHTML = renderTranscriptItemHtml(assistantItem({
          displayRule, text, sendState: 'failed', optimisticId: 'opt1', voiceAnswersInvalid: refused,
          voiceAnswersItemCount: 2, voiceAnswersStatus: { state: refused ? 'dropped' : 'bound', staleKeys: [] },
        }), CHROME);
        assert.equal(container.querySelector('[data-voice-answers-count], [data-voice-answers-status], [data-question-voice-plain]'), null, displayRule);
        if (text) assert.ok(container.textContent?.includes(text), 'existing non-user rendering survives');
      }
    }
  }
});

test('P6: daemon dropped metadata reaches the USER row through the shared selector', () => {
  const controller = controllerWithEvents([
    makeEvent({ kind: 'USER', text: 'Spoken answer', meta: { voice_answers_status: { state: 'dropped', reason: 'identity_mismatch', stale_keys: ['q1'] } } }),
  ]);
  const before = JSON.stringify(controller.getState());
  const { container } = newDom();
  renderStreamTranscript(STREAM, container, { store: controller as never, chrome: CHROME });
  assert.equal(container.querySelector('[data-voice-answers-status]')?.textContent, "Couldn't attach questions");
  assert.equal(container.querySelector('.slot-chat-user-bubble')?.textContent, 'Spoken answer');
  assert.equal(container.querySelector('[data-question-voice-plain]'), null);
  assert.equal(JSON.stringify(controller.getState()), before, 'status rendering does not change store state');
});

test('P6: host refusal reaches the failed row and rendering never dispatches an automatic retry', async () => {
  const controller = controllerWithEvents([]);
  let sends = 0;
  controller.setSendBridge(async () => {
    sends += 1;
    return { ok: false, error_code: 'voice_answers_invalid', error: 'Voice answers binding is invalid' };
  });
  const optimisticId = controller.sendTurn(STREAM, 'Spoken answer');
  await new Promise((resolve) => setTimeout(resolve, 0));
  const before = JSON.stringify(controller.getState());
  const { container } = newDom();
  renderStreamTranscript(STREAM, container, { store: controller as never, chrome: CHROME });
  assert.equal(container.querySelector('[data-voice-answers-status]')?.textContent, "Couldn't attach questions");
  assert.equal(container.querySelector('[data-question-voice-plain]')?.getAttribute('data-optimistic-id'), optimisticId);
  assert.equal(container.querySelector('.slot-chat-send-retry'), null);
  assert.equal(sends, 1, 'only the operator-requested initial send was dispatched');
  assert.equal(JSON.stringify(controller.getState()), before, 'rendering does not rewrite the failed send');
});

test('B1: a sending optimistic row renders a "sending…" affordance + is-sending class', () => {
  const html = renderTranscriptItemHtml(userItem({ sendState: 'sending' }), CHROME);
  assert.ok(/slot-chat-row is-user is-sending/.test(html), 'row carries is-sending');
  assert.ok(/slot-chat-send-status is-sending/.test(html), 'status node present');
  assert.ok(/sending…/.test(html), 'shows sending… label (no fabricated timer)');
  assert.ok(!/\d+s/.test(html), 'no timer/seconds rendered in the sending affordance');
});

test('B1: failed and cancelled rows render their affordances', () => {
  const failed = renderTranscriptItemHtml(userItem({ sendState: 'failed' }), CHROME);
  assert.ok(/is-user is-failed/.test(failed) && /Failed to send/.test(failed), 'failed affordance');
  const cancelled = renderTranscriptItemHtml(userItem({ sendState: 'cancelled' }), CHROME);
  assert.ok(/is-user is-cancelled/.test(cancelled) && /Cancelled/.test(cancelled), 'cancelled affordance');
});

test('B4: a queued row renders a "queued" affordance + is-queued class', () => {
  const html = renderTranscriptItemHtml(userItem({ sendState: 'queued' }), CHROME);
  assert.ok(/is-user is-queued/.test(html), 'row carries is-queued');
  assert.ok(/slot-chat-send-status is-sending/.test(html) && />sending…</.test(html), 'local queue metadata is not provider proof');
});

test('C4: a provider-queued row renders Queued (is-queued), not sending…, via receiptCaption or providerQueued', () => {
  const byCaption = renderTranscriptItemHtml(userItem({ sendState: undefined, receiptCaption: 'queued', providerQueued: true }), CHROME);
  assert.ok(/slot-chat-send-status is-queued/.test(byCaption) && />Queued</.test(byCaption), byCaption);
  assert.ok(!/sending…/.test(byCaption));
  assert.ok(!/is-user is-queued/.test(byCaption), 'row class stays tied to the client-side hold sendState');
  // Non-latest rows carry no receiptCaption but still flag providerQueued.
  const byFlag = renderTranscriptItemHtml(userItem({ sendState: undefined, providerQueued: true }), CHROME);
  assert.ok(/slot-chat-send-status is-queued/.test(byFlag) && />Queued</.test(byFlag), byFlag);
  // Once the echo correlates the caption is Sent and the flag is gone.
  const sent = renderTranscriptItemHtml(userItem({ sendState: undefined, receiptCaption: 'sent' }), CHROME);
  assert.ok(/is-sent/.test(sent) && !/is-queued/.test(sent), sent);
});

test('C4/C12: send.result provider_queued shows Queued through the controller, even when the send bridge resolves afterwards; echo then flips to Sent', async () => {
  const controller = new ChatStoreController();
  let resolveBridge: (v: { ok: boolean; provider_queued?: boolean }) => void = () => {};
  controller.setSendBridge(() => new Promise((r) => { resolveBridge = r; }));
  controller.applyFrame({ type: 'snapshot', events: [], sessions: [makeSession()], drafts: {} });
  const a = newDom();
  mountSlotTranscript(a.container, STREAM, { store: controller as never, chrome: CHROME });
  const optimisticId = controller.sendTurn(STREAM, 'mid-turn message');
  await new Promise((r) => setTimeout(r, 0));
  const requestId = controller.getState().optimisticSends?.[optimisticId]?.request_id as string;
  assert.ok(a.container.querySelector('.slot-chat-send-status.is-sending'), 'sending before the daemon replies');

  controller.applyFrame({ type: 'send.result', request_id: requestId, delivery: 'landed', submission_confirmed: true, provider_queued: true, reason: 'provider_queued' });
  resolveBridge({ ok: true, provider_queued: true });
  await new Promise((r) => setTimeout(r, 0));
  const queued = a.container.querySelector('.slot-chat-send-status.is-queued');
  assert.ok(queued, a.container.innerHTML);
  assert.equal(queued!.firstChild?.textContent, 'Queued');
  assert.equal(queued!.querySelector('.slot-chat-send-now')?.textContent, 'Send now');
  assert.equal(a.container.querySelector('.slot-chat-send-status.is-sending'), null);
  assert.equal(controller.getState().optimisticSends?.[optimisticId]?.status, 'acked');

  controller.applyFrame({ type: 'chat.event', event: makeEvent({ daemon_seq: 9, kind: 'USER', text: 'mid-turn message', stream_id: STREAM, optimistic_id: optimisticId, raw: { receipt_state: 'landed', receipt_delivery: 'landed' } }) });
  assert.equal(a.container.querySelector('.slot-chat-send-status.is-queued'), null, 'no is-queued after the echo');
  assert.equal(a.container.querySelector('.slot-chat-send-status')?.textContent, 'Sent');
});

test('C4: provider_queued arriving only on the send bridge result also shows Queued', async () => {
  const controller = new ChatStoreController();
  controller.setSendBridge(async () => ({ ok: true, provider_queued: true }));
  controller.applyFrame({ type: 'snapshot', events: [], sessions: [makeSession()], drafts: {} });
  const a = newDom();
  mountSlotTranscript(a.container, STREAM, { store: controller as never, chrome: CHROME });
  const optimisticId = controller.sendTurn(STREAM, 'bridge-only');
  const requestId = controller.getState().optimisticSends?.[optimisticId]?.request_id as string;
  await new Promise((r) => setTimeout(r, 0));
  controller.applyFrame({ type: 'send.result', request_id: requestId, delivery: 'landed', submission_confirmed: true });
  assert.equal(controller.getState().optimisticSends?.[optimisticId]?.provider_queued, true, 'bridge result provider_queued retained across the later plain ack');
  assert.equal(a.container.querySelector('.slot-chat-send-status.is-queued')?.firstChild?.textContent, 'Queued');
});

test('C12: an idle landed send.result (no provider_queued) shows Sent before the echo', async () => {
  const controller = new ChatStoreController();
  controller.setSendBridge(async () => ({ ok: true }));
  controller.applyFrame({ type: 'snapshot', events: [], sessions: [makeSession()], drafts: {} });
  const a = newDom();
  mountSlotTranscript(a.container, STREAM, { store: controller as never, chrome: CHROME });
  const optimisticId = controller.sendTurn(STREAM, 'idle message');
  const requestId = controller.getState().optimisticSends?.[optimisticId]?.request_id as string;
  controller.applyFrame({ type: 'send.result', request_id: requestId, delivery: 'landed', submission_confirmed: true });
  await new Promise((r) => setTimeout(r, 0));
  assert.equal(a.container.querySelector('.slot-chat-send-status')?.textContent, 'Sent');
  assert.equal(a.container.querySelector('.slot-chat-send-status.is-queued'), null);
});

test('native queue: mountSlotTranscript shows mid-turn sends as sending immediately', async () => {
  const controller = new ChatStoreController();
  controller.setSendBridge(async () => ({ ok: true }));
  controller.applyFrame({ type: 'snapshot', events: [], sessions: [makeSession()], drafts: {} });
  const a = newDom();
  mountSlotTranscript(a.container, STREAM, { store: controller as never, chrome: CHROME });

  controller.sendTurn(STREAM, 'first'); // begins the turn
  controller.sendTurn(STREAM, 'follow up');
  await new Promise((r) => setTimeout(r, 0));
  assert.equal(a.container.querySelector('.slot-chat-send-status.is-queued'), null, 'no queued affordance for native-queued send');
  assert.ok(a.container.querySelector('.slot-chat-send-status.is-sending'), 'mid-turn send renders as sending immediately');
});

test('B1: a confirmed user row (no sendState) renders an ordinary bubble (no status node)', () => {
  const html = renderTranscriptItemHtml(userItem({ sendState: undefined }), CHROME);
  assert.ok(/slot-chat-row is-user/.test(html), 'ordinary user row');
  assert.ok(!/slot-chat-send-status/.test(html), 'no status node for a confirmed bubble');
  assert.ok(!/ is-sending| is-failed| is-cancelled/.test(html), 'no send-state class');
});

test('G1: user image attachments render inline media bubbles with local viewer src', () => {
  const html = renderTranscriptItemHtml(userItem({
    text: 'caption',
    attachments: [{
      key: 'a'.repeat(64),
      mime: 'image/png',
      width: 640,
      height: 480,
      bytes: 1234,
      uri: 'blob:local-preview',
      name: 'photo.png',
    }],
  }), CHROME);
  const { container } = newDom();
  container.innerHTML = html;
  const media = container.querySelector('.slot-chat-media-button') as HTMLElement;
  assert.ok(media, 'media button rendered');
  assert.equal(media.dataset.viewerSrc, 'blob:local-preview');
  assert.equal(media.dataset.attachmentKey, 'a'.repeat(64));
  assert.ok(container.querySelector('.slot-chat-media-img[src="blob:local-preview"]'), 'image uses local preview src');
});

test('G1: server-keyed image attachments render a lazy blob placeholder', () => {
  const html = renderTranscriptItemHtml(userItem({
    text: '',
    attachments: [{
      key: 'b'.repeat(64),
      mime: 'image/jpeg',
      width: 10,
      height: 20,
    }],
  }), CHROME);
  const { container } = newDom();
  container.innerHTML = html;
  const media = container.querySelector('.slot-chat-media-button') as HTMLElement;
  const img = container.querySelector('.slot-chat-media-img') as HTMLElement;
  assert.equal(media.dataset.attachmentKey, 'b'.repeat(64));
  assert.equal(media.dataset.attachmentMime, 'image/jpeg');
  assert.equal(img.getAttribute('data-needs-blob'), '1');
  assert.ok(container.textContent?.includes('Loading image'), 'placeholder label rendered before fetch');
});

function assistantItem(over: Record<string, unknown> = {}) {
  return {
    id: 'a1', timestampLabel: '', label: '', tone: 'assistant', provider: 'claude', source: '',
    text: '', kind: 'ASSIST', isUser: false, eventCase: 'assistant-message',
    displayRule: 'bubble:assistant',
    ...over,
  } as never;
}

test('G1b: agent-authored image renders an inline media bubble inside the assistant card', () => {
  const html = renderTranscriptItemHtml(assistantItem({
    text: 'here is the chart',
    attachments: [{ key: 'c'.repeat(64), mime: 'image/png', width: 800, height: 600 }],
  }), CHROME);
  const { container } = newDom();
  container.innerHTML = html;
  assert.ok(container.querySelector('.slot-chat-assistant-card'), 'assistant card rendered');
  const media = container.querySelector('.slot-chat-assistant-card .slot-chat-media-button') as HTMLElement;
  assert.ok(media, 'media button rendered inside the assistant card');
  assert.equal(media.dataset.attachmentKey, 'c'.repeat(64));
  assert.equal(media.dataset.attachmentMime, 'image/png');
});

test('G1b: caption-less agent image still renders the assistant media bubble', () => {
  const html = renderTranscriptItemHtml(assistantItem({
    text: '',
    attachments: [{ key: 'd'.repeat(64), mime: 'image/jpeg' }],
  }), CHROME);
  const { container } = newDom();
  container.innerHTML = html;
  assert.ok(
    container.querySelector('.slot-chat-assistant-card .slot-chat-media-button'),
    'media renders inside the assistant card even with an empty caption',
  );
});

test('HTTPS local-file links carry the displayed row identity and complete target', () => {
  const dom = new JSDOM('', { url: 'https://pentacle.example/' });
  const prior = Object.getOwnPropertyDescriptor(globalThis, 'window');
  Object.defineProperty(globalThis, 'window', { configurable: true, value: dom.window });
  try {
    const controller = controllerWithEvents([
      makeEvent({ daemon_seq: 77, kind: 'ASSIST_TEXT',
        text: 'Open [drive](C:/examples/review.xlsx), [first](</tmp/a review.csv>), [second](/tmp/second.csv), and [site](https://example.test/).' }),
    ], { session_generation: 'generation-77' });
    const html = renderTranscriptTimelineHtml(controller.selectSessionDetail(STREAM) as never, CHROME);
    const container = dom.window.document.createElement('div');
    container.innerHTML = html;
    const links = Array.from(container.querySelectorAll('a.is-local-file')) as HTMLAnchorElement[];
    assert.equal(links.length, 3);
    assert.deepEqual(links.map(anchor => new URL(anchor.href).searchParams.get('target')),
      ['C:/examples/review.xlsx', '/tmp/a%20review.csv', '/tmp/second.csv']);
    assert.ok(links.every(anchor => {
      const route = new URL(anchor.href);
      return route.searchParams.get('stream_id') === 'hostc:codex-hostc-1'
        && route.searchParams.get('generation') === 'generation-77'
        && route.searchParams.get('seq') === '77';
    }));
    assert.equal(container.querySelector('a[href="https://example.test/"]')?.textContent, 'site');
    assert.match(container.textContent || '', /drive/);
    assert.equal(container.querySelector('a[href^="C:"]'), null);
    assert.doesNotMatch(links[0].getAttribute('href') || '', /path=|host=|link=/);

    const peerStream = 'peer-a:codex-peer-a-1';
    const peer = controllerWithEvents([
      makeEvent({ stream_id: peerStream, daemon_seq: 88, kind: 'ASSIST_TEXT', text: '[drive](C:/examples/review.xlsx)' }),
    ], { stream_id: peerStream, host: 'peer-a', session_generation: 'generation-88' });
    container.innerHTML = renderTranscriptTimelineHtml(peer.selectSessionDetail(peerStream) as never, CHROME);
    const peerAnchor = container.querySelector('a.is-local-file') as HTMLAnchorElement | null;
    assert.equal(new URL(peerAnchor!.href).searchParams.get('target'), 'C:/examples/review.xlsx');
  } finally {
    if (prior) Object.defineProperty(globalThis, 'window', prior);
    else delete (globalThis as { window?: unknown }).window;
    dom.window.close();
  }
});

test('unsupported historical attachment metadata never becomes an image', () => {
  const html = renderTranscriptItemHtml(assistantItem({
    text: 'legacy attachment',
    attachments: [{ key: 'e'.repeat(64), mime: 'application/pdf', name: '<unsafe>.pdf' }],
  }), CHROME);
  const { container } = newDom();
  container.innerHTML = html;
  assert.equal(container.querySelector('.slot-chat-media-img'), null);
  assert.equal(container.querySelector('.slot-chat-media-button'), null);
  assert.match(container.textContent || '', /unavailable preview/);
  assert.equal(container.querySelector('unsafe'), null);
});

test('consecutive subagents and answers group with accessible expandable bodies', () => {
  const items = [
    assistantItem({ id: 'agent-1', timestamp: '2026-09-26T10:00:00Z', tone: 'agent', displayRule: 'bubble:agent', label: 'v2-one', text: 'GATE — checked <private>' }),
    assistantItem({ id: 'agent-2', timestamp: '2026-09-26T10:00:01Z', tone: 'agent', displayRule: 'bubble:agent', label: 'v2-two', text: 'BLOCKER — needs repair' }),
    userItem({ id: 'answer-1', timestamp: '2026-09-26T10:00:02Z', eventCase: 'agent-question-answer', text: 'Operator answered: Yes\nNote: Keep this note' }),
    userItem({ id: 'answer-2', timestamp: '2026-09-26T10:00:03Z', eventCase: 'agent-question-answer', text: 'Operator answered: Later' }),
  ];
  const { container } = newDom();
  container.innerHTML = renderTranscriptTimelineHtml({ streamId: STREAM, transcriptItems: items } as never, CHROME);
  const group = container.querySelector('details.slot-chat-v3-subagent-group');
  assert.ok(group);
  assert.equal(group!.querySelectorAll('details.slot-chat-v3-subagent').length, 2);
  assert.match(group!.textContent || '', /1 blocker/);
  assert.match(group!.textContent || '', /checked <private>/);
  assert.equal(group!.querySelector('private'), null);
  const answers = container.querySelector('details.slot-chat-v3-answers');
  assert.ok(answers);
  assert.match(answers!.querySelector('summary')!.getAttribute('aria-label') || '', /2 answered questions/);
  assert.match(answers!.textContent || '', /Keep this note/);
});

test('an opened group of agent reports or answers stays open as the group grows', () => {
  const agent = (n: number) => assistantItem({ id: `agent-${n}`, timestamp: `2026-09-26T10:00:0${n}Z`, tone: 'agent', displayRule: 'bubble:agent', label: `v2-${n}`, text: `GATE — step ${n}` });
  const answer = (n: number) => userItem({ id: `answer-${n}`, timestamp: `2026-09-26T10:01:0${n}Z`, eventCase: 'agent-question-answer', text: `Operator answered: ${n}` });
  const html = (agents: number, answers: number) => renderTranscriptTimelineHtml({ streamId: STREAM, transcriptItems: [
    ...Array.from({ length: agents }, (_, i) => agent(i + 1)), ...Array.from({ length: answers }, (_, i) => answer(i + 1)),
  ] } as never, CHROME);
  const { container } = newDom();
  replaceTranscriptHtml(container, html(2, 2));
  container.querySelector<HTMLDetailsElement>('details.slot-chat-v3-subagent-group')!.open = true;
  container.querySelector<HTMLDetailsElement>('details.slot-chat-v3-answers')!.open = true;
  replaceTranscriptHtml(container, html(3, 3));
  const group = container.querySelector<HTMLDetailsElement>('details.slot-chat-v3-subagent-group')!;
  assert.match(group.querySelector('summary')!.getAttribute('aria-label') || '', /3 subagent updates/);
  assert.equal(group.open, true, 'a third agent report does not close the group');
  assert.equal(container.querySelector<HTMLDetailsElement>('details.slot-chat-v3-answers')!.open, true, 'a third answer does not close the answers');
  replaceTranscriptHtml(container, renderTranscriptTimelineHtml({ streamId: 'other:stream', transcriptItems: [agent(1), agent(2), agent(3)] } as never, CHROME));
  assert.equal(container.querySelector<HTMLDetailsElement>('details.slot-chat-v3-subagent-group')!.open, false, 'another chat starts closed');
});

test('an opened agent row stays readable when it becomes a group, and an open group survives older rows joining it', () => {
  const agent = (n: number) => assistantItem({ id: `agent-${n}`, timestamp: `2026-09-26T10:00:0${n}Z`, tone: 'agent', displayRule: 'bubble:agent', label: `v2-${n}`, text: `GATE — step ${n}` });
  const answer = (n: number) => userItem({ id: `answer-${n}`, timestamp: `2026-09-26T10:01:0${n}Z`, eventCase: 'agent-question-answer', text: `Operator answered: ${n}` });
  const paint = (container: HTMLElement, items: unknown[], streamId = STREAM) =>
    replaceTranscriptHtml(container, renderTranscriptTimelineHtml({ streamId, transcriptItems: items } as never, CHROME));
  const shownText = (el: Element) => { for (let d = el.closest('details'); d; d = d.parentElement!.closest('details')) if (!(d as HTMLDetailsElement).open) return false; return true; };
  const { container } = newDom();
  paint(container, [agent(2)]);
  container.querySelector<HTMLDetailsElement>('details.slot-chat-v3-subagent')!.open = true;
  paint(container, [agent(2), agent(3)]);
  const child = container.querySelector('details.slot-chat-v3-subagent-group details.slot-chat-v3-subagent pre')!;
  assert.match(child.textContent || '', /step 2/);
  assert.equal(shownText(child), true, 'the opened report is still on screen inside its new group');
  paint(container, [agent(2), agent(3), answer(2), answer(3)]);
  for (const el of container.querySelectorAll<HTMLDetailsElement>('details.slot-chat-v3-subagent-group, details.slot-chat-v3-answers')) el.open = true;
  paint(container, [agent(1), agent(2), agent(3), answer(1), answer(2), answer(3)]);
  assert.equal(container.querySelector<HTMLDetailsElement>('details.slot-chat-v3-subagent-group')!.open, true, 'older reports joining at the top keep the group open');
  assert.equal(container.querySelector<HTMLDetailsElement>('details.slot-chat-v3-answers')!.open, true, 'older answers joining at the top keep them open');
  const group = container.querySelector<HTMLDetailsElement>('details.slot-chat-v3-subagent-group')!;
  group.querySelector<HTMLDetailsElement>('details.slot-chat-v3-subagent')!.open = true;
  group.open = false;
  paint(container, [agent(1), agent(2), agent(3), agent(4)]);
  assert.equal(container.querySelector<HTMLDetailsElement>('details.slot-chat-v3-subagent-group')!.open, false, 'a group its reader closed stays closed');
  paint(container, [agent(1), agent(2), agent(3)], 'other:stream');
  assert.equal(container.querySelector<HTMLDetailsElement>('details.slot-chat-v3-subagent-group')!.open, false, 'another chat starts closed');
});

test('bubble:assistant renders an assistant card with escaped text', () => {
  const controller = controllerWithEvents([
    makeEvent({ daemon_seq: 11, kind: 'ASSIST', text: 'Here is a plan <b>bold</b>' }),
  ]);
  const { container } = newDom();
  renderStreamTranscript(STREAM, container, { store: controller as never, chrome: CHROME });

  const card = container.querySelector('.slot-chat-row .slot-chat-assistant-card');
  assert.ok(card, 'assistant card rendered');
  assert.equal(container.querySelector('b'), null, 'inline <b> from assistant text not injected as element');
  assert.ok(container.innerHTML.includes('&lt;b&gt;bold&lt;/b&gt;'), 'assistant inline tag escaped');
});

test('activity:* renders an activity pill (dot + title + detail)', () => {
  // A THINK event -> activity:thinking. Include tools/system so it survives the
  // selector filter, then render. Use a two-line text to exercise title+detail.
  const controller = controllerWithEvents([
    makeEvent({ daemon_seq: 12, kind: 'THINK', text: 'Planning the change\nWill edit two files' }),
  ]);
  const detail = controller.selectSessionDetail(STREAM, { includeTools: true, includeSystem: true, visibleCount: 120, includeDraft: false });
  const activityItem = detail!.transcriptItems.find((it) => String(it.displayRule).startsWith('activity:'));
  assert.ok(activityItem, 'an activity item is present');

  const html = renderTranscriptItemHtml(activityItem!, CHROME);
  const { dom, container } = newDom();
  container.innerHTML = html;
  void dom;
  assert.ok(container.querySelector('.slot-chat-activity'), 'activity container present');
  assert.ok(container.querySelector('.slot-chat-activity-dot'), 'activity dot present');
  const body = container.querySelector('.slot-chat-activity-body');
  assert.ok(body, 'activity body present');
  assert.ok(body!.querySelector('b'), 'activity title <b> present');
  assert.ok(body!.querySelector('p'), 'activity detail <p> present for multi-line text');
});

test('agent-orch notification.answer renders as an expandable answered question', () => {
  const payload = {
    type: 'notification.answer',
    answer: {
      notification_id: 'q-19bccfa3',
      action_kind: 'select',
      label: 'hostc',
      selections: ['hostc'],
      note: 'Use the orchestrator.',
    },
  };
  const controller = controllerWithEvents([
    makeEvent({
      daemon_seq: 121,
      kind: 'USER',
      text: `[from daemon:notifications]\n[tell:notification-answer-q-19bccfa3]${JSON.stringify(payload)}`,
    }),
  ]);
  const { container } = newDom();
  renderStreamTranscript(STREAM, container, { store: controller as never, chrome: CHROME });

  assert.ok(container.querySelector('details.slot-chat-v3-answers'), 'answered question group rendered');
  assert.ok(container.textContent?.includes('hostc'), 'selected label rendered');
  assert.ok(container.textContent?.includes('Use the orchestrator.'), 'note rendered');
  assert.equal(container.textContent?.includes('notification.answer'), false, 'raw JSON suppressed');
});

test('proven notification answer correction leaves one durable full answer card', () => {
  const notificationId = answerWire.notification_id;
  const before = answerWire.before_proof.event;
  const correction = answerWire.correction.event;
  const answerStream = correction.stream_id;
  const controller = controllerWithEvents([before], {
    stream_id: answerStream,
    host: correction.host,
    provider: correction.provider,
    session_name: correction.session_name,
  });
  // pentacle__message_envelope_format_registry_2026_09: untagged markers fail closed.
  assert.equal(
    controller.selectSessionDetail(answerStream, { visibleCount: 'all' })?.transcriptItems.length,
    0,
    'An untagged notification marker stays hidden before its proof arrives.',
  );

  controller.applyFrame({
    type: 'chat.event',
    event: correction,
  });
  const { container } = newDom();
  const detail = controller.selectSessionDetail(answerStream, { visibleCount: 'all' });
  container.innerHTML = renderTranscriptTimelineHtml(detail, CHROME, {
    resolvedQuestions: [{
      notification_id: notificationId,
      state: 'resolved',
      resolved_at: '2026-05-25T12:00:01.000Z',
      question: {
        question_id: 'q-synthetic-answer',
        state: 'answered',
        options: [{ label: 'Approve release', value: 'approve' }],
        answer: { selections: ['approve'], note: 'Keep the operator note.' },
      },
    }],
  });

  assert.equal(container.querySelectorAll('details.slot-chat-v3-answers').length, 1);
  assert.match(container.textContent || '', /Approve release/);
  assert.match(container.textContent || '', /Keep the operator note\./);
  assert.equal((container.textContent || '').includes('[pentacle-notice:'), false);

  const copied = controllerWithEvents([answerWire.explicit_user_copy.event], {
    stream_id: answerStream,
    host: correction.host,
    provider: correction.provider,
    session_name: correction.session_name,
  });
  assert.equal(copied.selectSessionDetail(answerStream, { visibleCount: 'all' })?.transcriptItems.length, 1);
});

test('agent-orch prompt.ask.ok renders as a compact desktop ask confirmation', () => {
  const payload = {
    type: 'prompt.ask.ok',
    ok: true,
    question: {
      question_id: 'q-19bccfa3',
      state: 'open',
      envelope: {
        title: 'Choose a host',
        question_id: 'q-19bccfa3',
      },
    },
  };
  const controller = controllerWithEvents([
    makeEvent({
      daemon_seq: 122,
      kind: 'TOOL_RESULT',
      text: JSON.stringify(payload),
      raw: { source: 'claude-jsonl', tool_name: 'Bash', is_error: false },
    }),
  ]);
  const { container } = newDom();
  renderStreamTranscript(STREAM, container, { store: controller as never, chrome: CHROME });

  assert.ok(container.querySelector('.slot-chat-activity'), 'ask activity row rendered');
  assert.ok(container.textContent?.includes('Asked: Choose a host (q-19bccfa3)'), 'question title/id rendered');
  assert.equal(container.textContent?.includes('prompt.ask.ok'), false, 'raw ask envelope suppressed');
});

test('terminal:divider renders a terminal divider row when showTurnDuration is enabled', () => {
  // Converged parity behavior (shared pentacle-chat-core): a raw "Worked for"
  // terminal-furniture line is classified as hidden furniture by
  // isTerminalFurnitureText and is NOT surfaced as a durable transcript row —
  // the same suppression mobile applies. So it must not appear as a
  // terminal:divider item in the selected detail.
  const controller = controllerWithEvents([
    makeEvent({ daemon_seq: 13, kind: 'ASSIST', text: '──────── Worked for 2m 30s ────────' }),
  ]);
  const detail = controller.selectSessionDetail(STREAM, { includeSystem: true, visibleCount: 120, includeDraft: false });
  const surfacedFurniture = detail!.transcriptItems.find((it) => it.displayRule === 'terminal:divider');
  assert.ok(!surfacedFurniture, 'raw "Worked for" terminal furniture stays hidden, not surfaced as a transcript row');

  // The showTurnDuration render path still renders a terminal:divider row when a
  // divider item IS present, so the desktop turn-duration toggle keeps working
  // for any surfaced divider.
  const dividerItem = {
    id: 'divider-13', timestampLabel: '12:00', label: '', tone: 'assistant', provider: 'codex', source: '',
    text: 'Worked for 2m 30s', kind: 'ASSIST', isUser: false, eventCase: 'terminal-divider',
    displayRule: 'terminal:divider',
  } as never;
  const { container } = newDom();
  container.innerHTML = renderTranscriptItemHtml(dividerItem, CHROME, { showTurnDuration: true });
  assert.ok(container.querySelector('.slot-chat-terminal-divider'), 'terminal divider rendered');
  assert.ok(/Worked for/.test(container.textContent || ''), 'divider label present');
});

test('showTurnDuration defaults off and suppresses terminal:divider rows', () => {
  const dividerItem = {
    id: 'divider-1', timestampLabel: '12:00', label: '', tone: 'assistant', provider: 'codex', source: '',
    text: 'Worked for 2m 30s', kind: 'ASSIST', isUser: false, eventCase: 'terminal-divider',
    displayRule: 'terminal:divider',
  } as never;

  assert.equal(renderTranscriptItemHtml(dividerItem, CHROME), '', 'direct item render suppresses divider by default');
  const html = renderTranscriptTimelineHtml({ transcriptItems: [dividerItem] } as never, CHROME);
  assert.equal(html, '', 'timeline suppresses divider and its timestamp by default');
});

test('showTurnDuration defaults off and suppresses only activity:turn-summary', () => {
  const turnSummary = {
    id: 'summary-1', timestampLabel: '12:00', label: '', tone: 'assistant', provider: 'claude', source: '',
    text: 'Turn complete', kind: 'SYSTEM', isUser: false, eventCase: 'turn-summary',
    displayRule: 'activity:turn-summary',
  } as never;
  const thinking = {
    id: 'thinking-1', timestampLabel: '12:01', label: '', tone: 'assistant', provider: 'claude', source: '',
    text: 'Thinking\nKeeping this activity row', kind: 'THINK', isUser: false, eventCase: 'thinking',
    displayRule: 'activity:thinking',
  } as never;

  const html = renderTranscriptTimelineHtml({ transcriptItems: [turnSummary, thinking] } as never, CHROME);
  const { container } = newDom();
  container.innerHTML = html;
  assert.equal(container.textContent?.includes('Turn complete'), false, 'turn-summary activity is hidden by default');
  assert.ok(container.querySelector('.slot-chat-activity'), 'other activity rows still render');
  assert.ok(container.textContent?.includes('Thinking'), 'non-summary activity text remains visible');
});

test('showTurnDuration defaults off and suppresses inline timing annotations', () => {
  const item = {
    id: 'assist-1', timestampLabel: '', label: '', tone: 'assistant', provider: 'codex', source: '',
    text: 'Finished the change\nWorked for 1m 12s', kind: 'ASSIST', isUser: false, eventCase: 'assistant',
    displayRule: 'bubble:assistant',
  } as never;
  const hidden = renderTranscriptTimelineHtml({ transcriptItems: [item] } as never, CHROME);
  const shown = renderTranscriptTimelineHtml({ transcriptItems: [item] } as never, CHROME, { showTurnDuration: true });
  const { container } = newDom();
  container.innerHTML = hidden;
  assert.ok(container.querySelector('.slot-chat-assistant-card'), 'assistant card still renders');
  assert.equal(container.querySelector('.slot-chat-annotation.is-timing'), null, 'inline timing annotation hidden by default');
  assert.ok(container.textContent?.includes('Finished the change'), 'assistant prose remains visible');

  container.innerHTML = shown;
  assert.ok(container.querySelector('.slot-chat-annotation.is-timing'), 'inline timing annotation renders when enabled');
});

test('system:compacted renders a compacted marker row', () => {
  const controller = controllerWithEvents([
    makeEvent({ daemon_seq: 14, kind: 'ASSIST', text: 'Context Compacted to save tokens' }),
  ]);
  const detail = controller.selectSessionDetail(STREAM, { includeSystem: true, visibleCount: 120, includeDraft: false });
  const compactedItem = detail!.transcriptItems.find((it) => it.displayRule === 'system:compacted');
  assert.ok(compactedItem, 'system:compacted item present');

  const { container } = newDom();
  container.innerHTML = renderTranscriptItemHtml(compactedItem!, CHROME);
  assert.ok(container.querySelector('.slot-chat-compacted'), 'compacted marker rendered');
});

test('hidden:* items produce NO row', () => {
  // Working-status text -> hidden:status; the selector drops it from
  // transcriptItems. Even if a hidden item were forced through, the view
  // renders nothing for hidden:*.
  const controller = controllerWithEvents([
    makeEvent({ daemon_seq: 15, kind: 'ASSIST', text: 'Working (5s • esc to interrupt)' }),
  ]);
  const detail = controller.selectSessionDetail(STREAM, { includeTools: true, includeSystem: true, visibleCount: 120, includeDraft: false });
  assert.equal(
    detail!.transcriptItems.filter((it) => String(it.displayRule).startsWith('hidden:')).length,
    0,
    'selector drops hidden:* items entirely',
  );

  // Direct view guard: a synthetic hidden:* item renders to empty string.
  const synthetic = {
    id: 'x', timestampLabel: '', label: '', tone: 'assistant', provider: '', source: '',
    text: 'should not render', kind: 'ASSIST', isUser: false, eventCase: 'working-status',
    displayRule: 'hidden:status',
  } as never;
  assert.equal(renderTranscriptItemHtml(synthetic, CHROME), '', 'view renders nothing for hidden:* item');
});

test('multi-slot routing: stream A content appears only in container A, B only in B', () => {
  const STREAM_A = 'hostc:codex-hostc-1';
  const STREAM_B = 'hostb:claude-1';
  const controller = new ChatStoreController();
  controller.applyFrame({
    type: 'snapshot',
    events: [],
    sessions: [
      makeSession(),
      makeSession({ stream_id: STREAM_B, host: 'hostb', provider: 'claude', session_name: 'claude-1', display_name: 'claude-1' }),
    ],
    drafts: {},
  });
  controller.applyFrame({ type: 'chat.event', event: makeEvent({ daemon_seq: 20, kind: 'USER', text: 'ALPHA-ONLY-MESSAGE', stream_id: STREAM_A }) });
  controller.applyFrame({ type: 'chat.event', event: makeEvent({ daemon_seq: 21, kind: 'USER', text: 'BRAVO-ONLY-MESSAGE', stream_id: STREAM_B, host: 'hostb', provider: 'claude', session_name: 'claude-1' }) });

  const a = newDom();
  const b = newDom();
  renderStreamTranscript(STREAM_A, a.container, { store: controller as never, chrome: CHROME });
  renderStreamTranscript(STREAM_B, b.container, { store: controller as never, chrome: CHROME });

  assert.ok(a.container.textContent!.includes('ALPHA-ONLY-MESSAGE'), 'A contains its own message');
  assert.ok(!a.container.textContent!.includes('BRAVO-ONLY-MESSAGE'), "A does NOT contain B's message");
  assert.ok(b.container.textContent!.includes('BRAVO-ONLY-MESSAGE'), 'B contains its own message');
  assert.ok(!b.container.textContent!.includes('ALPHA-ONLY-MESSAGE'), "B does NOT contain A's message");
});

test('mountSlotTranscript re-renders only when THIS stream content-version changes', () => {
  const STREAM_A = 'hostc:codex-hostc-1';
  const STREAM_B = 'hostb:claude-1';
  const controller = new ChatStoreController();
  controller.applyFrame({
    type: 'snapshot',
    events: [],
    sessions: [
      makeSession(),
      makeSession({ stream_id: STREAM_B, host: 'hostb', provider: 'claude', session_name: 'claude-1', display_name: 'claude-1' }),
    ],
    drafts: {},
  });
  controller.applyFrame({ type: 'chat.event', event: makeEvent({ daemon_seq: 30, kind: 'USER', text: 'first A', stream_id: STREAM_A }) });

  const a = newDom();
  const mount = mountSlotTranscript(a.container, STREAM_A, { store: controller as never, chrome: CHROME });
  assert.ok(a.container.textContent!.includes('first A'), 'initial paint shows A content');

  // A frame for STREAM_B bumps B's version, not A's. A's DOM must be untouched.
  const beforeHtml = a.container.innerHTML;
  controller.applyFrame({ type: 'chat.event', event: makeEvent({ daemon_seq: 31, kind: 'USER', text: 'first B', stream_id: STREAM_B, host: 'hostb', provider: 'claude', session_name: 'claude-1' }) });
  assert.equal(a.container.innerHTML, beforeHtml, "B's frame did not re-render slot A");

  // A frame for STREAM_A bumps A's version -> A re-renders with the new content.
  controller.applyFrame({ type: 'chat.event', event: makeEvent({ daemon_seq: 32, kind: 'USER', text: 'second A', stream_id: STREAM_A }) });
  assert.ok(a.container.textContent!.includes('second A'), 'A re-rendered after its own frame');

  mount.unmount();
  // After unmount, further A frames do not mutate the container.
  const afterUnmount = a.container.innerHTML;
  controller.applyFrame({ type: 'chat.event', event: makeEvent({ daemon_seq: 33, kind: 'USER', text: 'third A', stream_id: STREAM_A }) });
  assert.equal(a.container.innerHTML, afterUnmount, 'no re-render after unmount');
});

test('B1: mountSlotTranscript re-renders on an optimistic send STATUS change (not just content-version)', () => {
  const controller = new ChatStoreController();
  controller.applyFrame({ type: 'snapshot', events: [], sessions: [makeSession()], drafts: {} });

  const a = newDom();
  mountSlotTranscript(a.container, STREAM, { store: controller as never, chrome: CHROME });

  // Optimistic send → a 'sending' row appears (status change only, the event
  // content-version bump is incidental; the gate must also catch the status).
  const optimisticId = controller.sendTurn(STREAM, 'queued msg');
  assert.ok(a.container.textContent!.includes('sending…'), 'mount shows sending… after optimistic send');

  // Daemon marks it failed (status-only transition — no new event). The mount
  // MUST repaint the row to its failed affordance.
  const requestId = controller.getState().optimisticSends?.[optimisticId]?.request_id as string;
  controller.applyFrame({ type: 'send.result', request_id: requestId, delivery: 'not_landed', reason: 'boom' });
  assert.ok(!a.container.textContent!.includes('sending…'), 'sending… cleared after status change');
  assert.ok(a.container.textContent!.includes('Failed to send'), 'mount repainted to failed affordance');
});

// --- Markdown rendering in assistant bubbles (chat UI hardening batch 1) ---

function assistantHtml(text: string): string {
  return renderTranscriptItemHtml(
    { displayRule: 'bubble:assistant', text, isUser: false } as never,
    CHROME,
  );
}

test('markdown: ## heading renders a heading element, not literal text', () => {
  const html = assistantHtml('## Done');
  assert.ok(html.includes('slot-chat-md-heading'), 'heading class present');
  assert.ok(html.includes('slot-chat-md-h2'), 'level-2 class present');
  assert.ok(!html.includes('<div class="slot-chat-line">## Done</div>'), 'raw "## Done" not rendered literally');
});

test('markdown: **bold** -> <strong>, *italic* -> <em>, `code` -> <code>', () => {
  const html = assistantHtml('a **b** _c_ `d`');
  assert.ok(html.includes('<strong>b</strong>'), 'bold');
  assert.ok(html.includes('<em>c</em>'), 'italic');
  assert.ok(html.includes('<code class="slot-chat-md-icode">d</code>'), 'inline code');
});

test('markdown: lists + fenced code render structurally', () => {
  const ul = assistantHtml('- one\n- two');
  assert.ok(/<ul class="slot-chat-md-list"><li>one<\/li><li>two<\/li><\/ul>/.test(ul), ul);
  const code = assistantHtml('```js\nconst x = 1;\n```');
  assert.ok(code.includes('<pre class="slot-chat-md-code"'), 'code block');
  assert.ok(code.includes('data-lang="js"'), 'language preserved');
  assert.ok(code.includes('const x = 1;'), 'code text preserved');
});

test('copy affordances: message and code buttons carry source text, not rendered HTML', () => {
  const source = 'Here is **source** text.\n```js\nconst x = 1;\n```';
  const html = assistantHtml(source);
  const { container } = newDom();
  container.innerHTML = html;
  const messageCopy = container.querySelector('.slot-chat-message-copy') as HTMLButtonElement | null;
  const codeCopy = container.querySelector('.slot-chat-code-copy') as HTMLButtonElement | null;
  assert.ok(messageCopy, 'message copy button present');
  assert.ok(codeCopy, 'code copy button present');
  assert.equal(messageCopy!.dataset.copyText, source, 'message button copies raw message source');
  assert.equal(codeCopy!.dataset.copyText, 'const x = 1;', 'code button copies raw code text');
  assert.equal(messageCopy!.getAttribute('aria-label'), 'Copy message');
  assert.equal(codeCopy!.getAttribute('aria-label'), 'Copy code block');
});

test('markdown: GFM table renders as escaped table DOM with per-column alignment', () => {
  const html = assistantHtml([
    '| Name | Score | Note |',
    '| :--- | ---: | :---: |',
    '| **Ada** | 42 | `<ok>` |',
  ].join('\n'));
  assert.ok(html.includes('<table class="slot-chat-md-table">'), html);
  assert.ok(html.includes('<th style="text-align:left">Name</th>'), html);
  assert.ok(html.includes('<th style="text-align:right">Score</th>'), html);
  assert.ok(html.includes('<th style="text-align:center">Note</th>'), html);
  assert.ok(html.includes('<td class="is-short" style="text-align:left"><strong>Ada</strong></td>'), html);
  assert.ok(html.includes('<td class="is-short" style="text-align:center"><code class="slot-chat-md-icode">&lt;ok&gt;</code></td>'), html);
});

test('markdown: table cells whose shown text is 18 characters or fewer are marked short', () => {
  const html = assistantHtml([
    '| Stage | Owner | Note |',
    '|---|---|---|',
    '| **First switch** | [lead](https://example.invalid/a/very/long/path) | Today, late morning |',
    '| 0 | `x < y` | eighteen chars ok |',
  ].join('\n'));
  assert.ok(html.includes('<td class="is-short"><strong>First switch</strong></td>'), 'markup does not count');
  assert.match(html, /<td class="is-short"><a [^>]*>lead<\/a><\/td>/, 'a link counts its label, not its address');
  assert.ok(html.includes('<td>Today, late morning</td>'), '19 characters is not short');
  assert.ok(html.includes('<td class="is-short">0</td>'), html);
  assert.ok(html.includes('<td class="is-short"><code class="slot-chat-md-icode">x &lt; y</code></td>'), 'an entity is one character');
  assert.ok(html.includes('<td class="is-short">eighteen chars ok</td>'), html);
  assert.ok(html.includes('<th>Stage</th>'), 'headers carry no mark; they never wrap in the Next Web');
});

test('markdown escape-first: HTML payload is escaped, never injected', () => {
  const html = assistantHtml('Look: <script>alert(1)</script> and **<b>x</b>**');
  assert.ok(!/<script>/.test(html), 'no raw <script> tag');
  assert.ok(html.includes('&lt;script&gt;'), 'script escaped');
  // bold marker still works but its inner HTML is escaped
  assert.ok(html.includes('<strong>&lt;b&gt;x&lt;/b&gt;</strong>'), 'escaped inside strong');
});

test('markdown link: safe href -> anchor with noopener; unsafe -> text only', () => {
  const safe = assistantHtml('[docs](https://example.com)');
  assert.ok(safe.includes('<a class="slot-chat-md-link" href="https://example.com" target="_blank" rel="noopener noreferrer">docs</a>'), safe);
  const unsafe = assistantHtml('[x](javascript:alert(1))');
  assert.ok(!unsafe.includes('<a '), 'no anchor for javascript: href');
  assert.ok(unsafe.includes('x'), 'link text preserved');
});

test('markdown preserves non-prose handling: tool label + tree log unchanged', () => {
  const html = assistantHtml('Explored\n└ src/app.js\n\nFixed the **bug**.');
  assert.ok(html.includes('slot-chat-annotation is-label'), 'tool label preserved');
  assert.ok(html.includes('slot-chat-loglist'), 'tree-char log list preserved');
  assert.ok(html.includes('<strong>bug</strong>'), 'prose markdown still rendered');
});

test('notice rows (bare and pasted_content-wrapped) between ordinary rows never suppress an ordinary row', () => {
  const notice = (id: string) => `[pentacle-notice:notification-answer-${id}]\n[notification.answer]\nnotification_id=${id}\nanswer=done\nchoice=True\nby=operator`;
  const at = (minute: number) => `2026-09-27T14:${String(minute).padStart(2, '0')}:00.000Z`;
  const ordinary = [
    makeEvent({ daemon_seq: 1, kind: 'ASSIST', text: 'ORDINARY-A1 before the first answer', timestamp: at(40) }),
    makeEvent({ daemon_seq: 3, kind: 'ASSIST', text: 'ORDINARY-A2 after the bare notice', timestamp: at(42) }),
    makeEvent({ daemon_seq: 4, kind: 'USER', text: 'ORDINARY-U1 operator message', timestamp: at(51) }),
    makeEvent({ daemon_seq: 6, kind: 'ASSIST', text: 'ORDINARY-A3 after the wrapped notice', timestamp: at(53) }),
  ];
  const controller = controllerWithEvents([
    ordinary[0],
    makeEvent({ daemon_seq: 2, kind: 'USER', text: notice('8b9e1efb-65ba-40a2-996f-ebe865d271b6'), timestamp: at(41) }),
    ordinary[1],
    ordinary[2],
    makeEvent({ daemon_seq: 5, kind: 'USER', text: `<pasted_content id="8d21">\n${notice('a3a9abdc-7510-4489-8774-31300e7bfb12')}\n</pasted_content>`, timestamp: at(52) }),
    ordinary[3],
  ]);
  const detail = controller.selectSessionDetail(STREAM, { visibleCount: 'all' } as never);
  const resolvedQuestions = ['8b9e1efb-65ba-40a2-996f-ebe865d271b6', 'a3a9abdc-7510-4489-8774-31300e7bfb12'].map((id, index) => ({
    notification_id: id, state: 'answered', resolved_at: index ? at(52) : at(41),
    question: { question_id: `q-${index}`, state: 'answered', answer: { text: 'Done' } },
  }));
  const { container } = newDom();
  container.innerHTML = renderTranscriptTimelineHtml(detail, CHROME, { resolvedQuestions });
  const text = container.textContent || '';
  for (const event of ordinary) assert.ok(text.includes(String(event.text)), `ordinary row rendered: ${event.text}`);
  assert.equal(container.querySelectorAll('.slot-chat-assistant-card').length, 3);
  // Answered questions keep timeline position: the first group sits between A1 and A2.
  const html = container.innerHTML;
  const firstAnswers = html.indexOf('slot-chat-v3-answers');
  assert.ok(firstAnswers > html.indexOf('ORDINARY-A1') && firstAnswers < html.indexOf('ORDINARY-A2'));
});

test('composite published prose preserves markdown in one assistant card', () => {
  const html = renderTranscriptItemHtml(assistantItem({
    provider: 'composite', publishKind: 'prose',
    messageId: 'publication:publish:fixture-dispatch',
    text: '**One answer**\n\n- A list item\n\n`code`',
  }), CHROME);
  const { container } = newDom();
  container.innerHTML = html;
  assert.equal(container.querySelectorAll('.slot-chat-assistant-card').length, 1);
  assert.equal(container.querySelector('strong')?.textContent, 'One answer');
  assert.equal(container.querySelector('li')?.textContent, 'A list item');
  assert.equal(container.querySelector('code')?.textContent, 'code');
});

test('tagged multiline notification answer keeps every line in the answer element', () => {
  const answer = 'line one\n\nNote: this is answer text\n<script>plain text</script>\n';
  const controller = controllerWithEvents([makeEvent({
    daemon_seq: 130, kind: 'USER',
    text: '[pentacle-notice:notification-answer-fixture]\n[notification.answer]\nnotification_id=notification-fixture\ncustom_text_json="encoded"\nby=operator',
    message_envelope: { kind: 'notification_answer', id: 'notification-answer-fixture',
      schema_version: 1, notification_id: 'notification-fixture', custom_text: answer },
  })]);
  const { container } = newDom();
  renderStreamTranscript(STREAM, container, { store: controller as never, chrome: CHROME });
  const entry = container.querySelector('.slot-chat-v3-answer-entry');
  assert.ok(entry);
  assert.equal(entry.querySelector('div')?.textContent, answer);
  assert.equal(entry.querySelector('p'), null, 'answer continuation is not a note');
  assert.equal(entry.querySelector('script'), null, 'answer remains escaped plain text');
});

test('Next uses typed Design previews while legacy and malformed links keep their attachments', () => {
  const png = { key: 'a'.repeat(64), mime: 'image/png', bytes: 67 };
  const meta = {
    dashboard: 'design', target: { project_id: 'sample', design_id: 'orders', view_id: 'phone' },
    title: 'Phone & detail', subtitle: 'Orders', revision_id: 'b'.repeat(64),
  };
  const cases = [
    makeEvent({ daemon_seq: 1, text: 'Look here', attachments: [png], raw: { dashboard_link: meta } }),
    makeEvent({ daemon_seq: 2, text: '', raw: { dashboard_link: { dashboard: 'design' } } }),
    makeEvent({ daemon_seq: 3, text: 'Ordinary attachment', attachments: [png], raw: { dashboard_link: { ...meta, target: null } } }),
    makeEvent({ daemon_seq: 4, text: 'Text preview', raw: { dashboard_link: { dashboard: 'design', target: meta.target, revision_id: 'invalid' } } }),
  ];
  const controller = controllerWithEvents(cases);
  const detail = controller.selectSessionDetail(STREAM, { visibleCount: 120 });
  const { dom, container } = newDom();
  try {
    container.innerHTML = renderTranscriptTimelineHtml(detail, CHROME, { showDashboardLinks: true });
    const buttons = [...container.querySelectorAll('[data-next-design-link]')];
    assert.equal(buttons.length, 3);
    assert.equal(buttons[0].getAttribute('data-next-design-link'), '/next/design/sample/orders/phone?rev=' + meta.revision_id);
    assert.equal(buttons[0].querySelector('strong')?.textContent, 'Phone & detail');
    assert.equal(buttons[0].querySelector('img')?.getAttribute('data-media'),
      '/design-media/sample/' + meta.revision_id + '/design-preview/orders/phone');
    assert.equal(buttons[0].querySelector('img')?.getAttribute('data-png'), png.key);
    assert.match(buttons[0].closest('article')?.textContent || '', /Look here/);
    assert.equal(buttons[1].getAttribute('data-next-design-link'), '/next/design');
    assert.equal(buttons[1].textContent, 'Design');
    assert.equal(buttons[2].querySelector('strong')?.textContent, 'Text preview');
    assert.equal(buttons[2].querySelector('img'), null);
    assert.equal(container.querySelectorAll('.slot-chat-media-button').length, 1);

    container.innerHTML = renderTranscriptTimelineHtml(detail, CHROME);
    assert.equal(container.querySelector('[data-next-design-link]'), null);
    assert.equal(container.querySelectorAll('.slot-chat-media-button').length, 2);
    assert.match(container.textContent || '', /Look here/);

    for (const type of ['snapshot', 'stream_events']) {
      const restored = controllerWithEvents([]);
      restored.applyFrame({ type, stream_id: STREAM, sessions: [makeSession()], events: [cases[1]] });
      const saved = restored.selectSessionDetail(STREAM, { visibleCount: 120 });
      container.innerHTML = renderTranscriptTimelineHtml(saved, CHROME, { showDashboardLinks: true });
      assert.equal(container.querySelector('.next-design-chip')?.textContent, 'Design', type);
      assert.equal(renderTranscriptTimelineHtml(saved, CHROME), '', type);
    }
  } finally {
    dom.window.close();
  }
});

test('a Design card is today\'s markup plus the two dashboard attributes', () => {
  const png = { key: 'a'.repeat(64), mime: 'image/png', bytes: 67 };
  const revision = 'b'.repeat(64);
  const meta = { dashboard: 'design', target: { project_id: 'sample', design_id: 'orders', view_id: 'phone' },
    title: 'Phone', subtitle: 'Orders', revision_id: revision };
  const controller = controllerWithEvents([
    makeEvent({ daemon_seq: 1, text: 'Look here', attachments: [png], raw: { dashboard_link: meta } }),
    makeEvent({ daemon_seq: 2, text: '', raw: { dashboard_link: { dashboard: 'design' } } }),
  ]);
  const detail = controller.selectSessionDetail(STREAM, { visibleCount: 120 });
  const html = renderTranscriptTimelineHtml(detail, CHROME, { showDashboardLinks: true,
    dashboardBoards: [{ id: 'design', name: 'Shadow', kind: 'web-adapter' }] });
  const mark = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true"><rect x="4" y="4" width="7" height="7" rx="1.6"/><rect x="13" y="4" width="7" height="7" rx="1.6"/><rect x="4" y="13" width="7" height="7" rx="1.6"/><rect x="13" y="13" width="7" height="7" rx="1.6"/></svg>';
  const path = '/next/design/sample/orders/phone?rev=' + revision;
  // Byte for byte what Design drew before catalog links, with only the two attributes added.
  const before = [
    `<button class="next-design-preview" type="button" data-next-design-link="${path}" aria-pressed="false"><span class="next-design-preview-image" hidden><img alt="" data-media="/design-media/sample/${revision}/design-preview/orders/phone" data-png="${png.key}"></span><strong>Phone</strong><span class="next-design-preview-subtitle">${mark}Design · Orders</span></button>`,
    `<button class="next-design-preview next-design-chip" type="button" data-next-design-link="/next/design" aria-pressed="false">${mark}Design</button>`,
  ];
  const added = (markup: string, slot: string) => markup.replace('" aria-pressed', `" data-next-dashboard-link="${slot}" data-dashboard="design" aria-pressed`);
  assert.ok(html.includes(added(before[0], 'design:' + path)), html);
  assert.ok(html.includes(added(before[1], 'design:/next/design')), html);
});

test('catalog board links draw the Design card form only for boards this page can open', () => {
  const { catalogEntries } = require('../renderer/next/hosted_dashboards.js');
  const web = { script: 'web/fixture.js', sha256: 'c'.repeat(64) };
  const boards = catalogEntries({ boards: [
    { id: 'fixture-hosted', name: 'Fixture Hosted', kind: 'hosted-view', hosted: { url: 'https://fixture.example.ts.net/' } },
    { id: 'fixture-adapter', name: 'Fixture & Adapter', kind: 'web-adapter', web },
    { id: 'fixture-assets', name: 'Fixture Assets', kind: 'web-adapter', web, actions: ['assetGet'] },
    { id: 'fixture-household', name: 'Fixture Household', kind: 'web-adapter', web, actions: ['household'] },
    { id: 'fixture-hidden', name: 'Fixture Hidden', kind: 'web-adapter', web, visible: false },
    { id: 'fixture-report', name: 'Fixture Report', kind: 'report', report: {} },
  ] });
  const png = { key: 'd'.repeat(64), mime: 'image/png', bytes: 67 };
  const link = (dashboard_link: object, extra: object = {}) => ({ raw: { dashboard_link }, ...extra });
  const cases = [
    link({ dashboard: 'fixture-hosted' }, { text: 'Dashboard: fixture-hosted' }),
    link({ dashboard: 'fixture-adapter', target: { path: ['a', 'b'] }, subtitle: 'Shelf' }, { text: 'With picture', attachments: [png] }),
    link({ dashboard: 'fixture-assets', title: 'Item <one>' }, { text: 'Item <one>' }),
    link({ dashboard: 'fixture-missing' }, { text: 'Outside the catalog' }),
    link({ dashboard: 'fixture-hidden' }, { text: 'Hidden board', attachments: [png] }),
    link({ dashboard: 'fixture-report' }, { text: 'Report board' }),
    link({ dashboard: 'fixture-household' }, { text: 'Unsupported actions' }),
    link({ dashboard: 'fixture-hosted', target: { path: ['a'] } }, { text: 'Hosted with a target' }),
  ].map((fields, index) => makeEvent({ daemon_seq: index + 1, ...fields }));
  const detail = controllerWithEvents(cases).selectSessionDetail(STREAM, { visibleCount: 120 });
  const { dom, container } = newDom();
  try {
    container.innerHTML = renderTranscriptTimelineHtml(detail, CHROME, { showDashboardLinks: true, dashboardBoards: boards });
    const cards = [...container.querySelectorAll('[data-next-dashboard-link]')];
    assert.deepEqual(cards.map(card => card.getAttribute('data-next-dashboard-link')),
      ['hosted:fixture-hosted', 'adapter:fixture-adapter/a/b', 'adapter:fixture-assets']);
    assert.deepEqual(cards.map(card => card.getAttribute('data-dashboard')), ['fixture-hosted', 'fixture-adapter', 'fixture-assets']);
    assert.ok(cards.every(card => card.getAttribute('aria-pressed') === 'false' && !card.hasAttribute('data-next-design-link')));
    // A bare link is the chip with the mark and the board name, under its message text.
    assert.ok(cards[0].matches('.next-design-preview.next-design-chip'));
    assert.equal(cards[0].textContent, 'Fixture Hosted');
    assert.ok(cards[0].querySelector('svg'));
    assert.match(cards[0].closest('article')?.textContent || '', /Dashboard: fixture-hosted/);
    // A picture: the preview with the attachment as its only source.
    assert.equal(cards[1].querySelector('strong')?.textContent, 'With picture');
    assert.equal(cards[1].querySelector('.next-design-preview-subtitle')?.textContent, 'Fixture & Adapter · Shelf');
    assert.equal(cards[1].querySelector('img')?.getAttribute('data-png'), png.key);
    assert.equal(cards[1].querySelector('img')?.getAttribute('data-media'), '');
    // A title and no picture: the text preview.
    assert.ok(!cards[2].matches('.next-design-chip'));
    assert.equal(cards[2].querySelector('strong')?.textContent, 'Item <one>');
    assert.equal(cards[2].querySelector('img'), null);
    assert.equal(cards[2].querySelector('.next-design-preview-subtitle')?.textContent, 'Fixture Assets');
    // Everything else is the ordinary message, its text and picture.
    for (const text of ['Outside the catalog', 'Hidden board', 'Report board', 'Unsupported actions', 'Hosted with a target']) {
      assert.match(container.textContent || '', new RegExp(text));
    }
    assert.equal(container.querySelectorAll('.slot-chat-media-button').length, 1);
    // Without a catalog every catalog link is an ordinary message.
    container.innerHTML = renderTranscriptTimelineHtml(detail, CHROME, { showDashboardLinks: true });
    assert.equal(container.querySelector('[data-next-dashboard-link]'), null);
    assert.equal(container.querySelectorAll('.slot-chat-media-button').length, 2);
  } finally {
    dom.window.close();
  }
});

test('registered thread Design publication is a single native Chat preview live and after history replay', () => {
  const png = { key: 'a'.repeat(64), mime: 'image/png', size: 67 };
  const link = { dashboard: 'design', target: { project_id: 'sample', design_id: 'orders', view_id: 'phone' },
    title: 'Phone screen', subtitle: 'Orders', revision_id: 'b'.repeat(64) };
  const event = makeEvent({ daemon_seq: 7, kind: 'ASSIST_TEXT', text: '',
    message_id: 'publication:thread-post:fixture:design', publish_kind: 'prose', attachments: [png], raw: {
      assistant_composite: true, publish_kind: 'prose', dispatch_id: '', actor_stream_id: STREAM,
      published_by: { stream_id: STREAM, generation: 'fixture-generation' }, thread: { id: 'fixture-thread', title: 'Fixture' },
      dashboard_link: link,
    } });
  const { dom, container } = newDom();
  try {
    for (const ingress of ['live', 'snapshot', 'stream_events']) {
      const controller = controllerWithEvents(ingress === 'live' ? [event, event] : []);
      if (ingress !== 'live') controller.applyFrame({ type: ingress, stream_id: STREAM, sessions: [makeSession()], events: [event] });
      container.innerHTML = renderTranscriptTimelineHtml(controller.selectSessionDetail(STREAM), CHROME, { showDashboardLinks: true });
      const buttons = container.querySelectorAll('[data-next-design-link]');
      assert.equal(buttons.length, 1, ingress);
      assert.equal(buttons[0].getAttribute('data-next-design-link'), '/next/design/sample/orders/phone?rev=' + link.revision_id);
      assert.equal(buttons[0].querySelector('img')?.getAttribute('data-png'), png.key);
    }
  } finally { dom.window.close(); }
});

test('handoff notes stay visible with either duration setting and operator copies stay user messages', () => {
  const text = 'Continue the work.\n<fixture> ' + 'x'.repeat(300);
  const controller = controllerWithEvents([
    makeEvent({ kind: 'SYSTEM', raw: { subtype: 'handoff-initial-prompt' }, text }),
    makeEvent({ kind: 'USER', daemon_seq: 2, text }),
  ]);
  for (const includeSystem of [false, true]) {
    const detail = controller.selectSessionDetail(STREAM, { includeSystem, systemRows: 'timing-only' });
    const items = detail!.transcriptItems;
    assert.deepEqual(items.map(item => item.displayRule), ['system:handoff', 'bubble:user']);
    assert.equal(items[0].tone, 'system');
    assert.equal(items[0].isUser, false);
    const { container } = newDom();
    container.innerHTML = renderTranscriptItemHtml(items[0], CHROME);
    assert.equal(container.querySelector('.slot-chat-disclosure-label')?.textContent, 'System handoff');
    assert.ok(container.textContent?.includes(text));
    assert.equal(container.querySelector('.is-user, fixture'), null);
  }
});
