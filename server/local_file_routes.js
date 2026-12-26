'use strict';

const path = require('node:path');
const { spawn } = require('node:child_process');
const { Transform } = require('node:stream');
const {
  buildWebTranscriptDisplayBody,
} = require('../lib/local_file_links.cjs');
const { laneUpdateFromEvent } = require('../pentacle-chat-core/src/services/workLanes.ts');
const { FileReadError, openHostFileReader } = require('./local_file_reader');

const ROUTE = '/api/chat/local-file';
const MAX_CSV_PREVIEW_BYTES = 4 * 1024 * 1024;
const MAX_XLSX_PREVIEW_BYTES = 16 * 1024 * 1024;
const MAX_CSV_ROWS = 400;
const MAX_CSV_COLUMNS = 80;
const MAX_CSV_CELLS = 20000;
const MAX_XLSX_PREVIEW_OUTPUT = 2 * 1024 * 1024;
const XLSX_PREVIEW_SCRIPT = path.join(__dirname, '..', 'scripts', 'local_file_preview.py');
let eventInterpreterPromise;
const PRIVATE_HEADERS = {
  'cache-control': 'private, no-store',
  'x-content-type-options': 'nosniff',
  'referrer-policy': 'no-referrer',
  'content-security-policy': "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'; object-src 'none'",
};

class RouteError extends Error {
  constructor(status, message) { super(message); this.status = status; }
}

function escapeHtml(value) {
  return String(value ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

function sendHtml(res, status, body) {
  res.writeHead(status, { ...PRIVATE_HEADERS, 'content-type': 'text/html; charset=utf-8' });
  res.end(body);
}

function fileNameHeader(name) {
  const value = String(name || 'download').replace(/[\r\n\0]/g, '').slice(0, 240) || 'download';
  const ascii = value.replace(/[^A-Za-z0-9._-]/g, '_').slice(0, 80) || 'download';
  const encoded = encodeURIComponent(value).replace(/[!'()*]/g, char => `%${char.charCodeAt(0).toString(16).toUpperCase()}`);
  return `attachment; filename="${ascii}"; filename*=UTF-8''${encoded}`;
}

function parseRequest(req) {
  if (req.method !== 'GET') throw new RouteError(405, 'Only GET is supported.');
  const url = new URL(req.url, 'http://localhost');
  const allowed = new Set(['stream_id', 'generation', 'seq', 'target', 'mode']);
  for (const key of url.searchParams.keys()) {
    if (!allowed.has(key)) throw new RouteError(400, 'The file link is invalid.');
  }
  const get = key => {
    const values = url.searchParams.getAll(key);
    if (values.length > 1) throw new RouteError(400, 'The file link is invalid.');
    return values[0] ?? '';
  };
  const streamId = get('stream_id');
  const generation = get('generation');
  const seqText = get('seq');
  const target = get('target');
  const mode = get('mode') || 'preview';
  const colon = streamId.indexOf(':');
  const seq = Number(seqText);
  if (colon <= 0 || colon === streamId.length - 1 || /[\s\\/\0]/.test(streamId)
      || !/^[A-Za-z0-9._-]{1,160}$/.test(generation)
      || !/^\d{1,16}$/.test(seqText) || !Number.isSafeInteger(seq) || seq <= 0
      || !target || target.length > 8192 || /[\0\r\n]/.test(target)
      || !['preview', 'download'].includes(mode)) {
    throw new RouteError(400, 'The file link is invalid.');
  }
  return { streamId, generation, seq, target, mode };
}

function trustedHostFromStreamId(streamId) {
  if (typeof streamId !== 'string') return null;
  const colon = streamId.indexOf(':');
  if (colon <= 0 || colon === streamId.length - 1 || /[\s\\/\0]/.test(streamId)) return null;
  const hostId = streamId.slice(0, colon);
  return /^[A-Za-z0-9._-]{1,128}$/.test(hostId) ? hostId : null;
}

function displayedAuthorHost(event, kind, reply, identity) {
  if (kind !== 'TELL') {
    const sourceStreamId = event.stream_id === undefined ? reply.stream_id : event.stream_id;
    if (sourceStreamId !== identity.streamId || reply.stream_id !== identity.streamId) return null;
    return trustedHostFromStreamId(sourceStreamId);
  }
  const raw = event.raw && typeof event.raw === 'object' ? event.raw : {};
  const origin = raw.input_provenance;
  if (!origin || typeof origin !== 'object' || origin.kind !== 'peer' || origin.verified !== true
      || typeof origin.sender !== 'string' || !origin.sender
      || typeof origin.generation !== 'string' || !origin.generation
      || raw.sender !== origin.sender) return null;
  return trustedHostFromStreamId(origin.sender);
}

function unknownGeneration(error) {
  return error?.error_code === 'unknown_session'
    && /unknown transcript generation/i.test(String(error?.error || error?.message || ''));
}

async function readDisplayedEvent(chatStreamClient, identity) {
  const request = { streamId: identity.streamId, generation: identity.generation, limit: 1,
    beforeDaemonSeq: identity.seq + 1, chunkLimit: 1 };
  let reply;
  try {
    reply = await chatStreamClient.requestStreamEventsRaw(request);
  } catch (error) {
    if (!unknownGeneration(error)) throw new RouteError(404, 'This chat history is unavailable.');
    // Some visible historical transcripts have no generation checkpoint. The
    // existing current-history read returns the lifecycle it actually read;
    // accept it only when it matches the generation shown by this row.
    try {
      reply = await chatStreamClient.requestStreamEventsRaw({ ...request, generation: undefined });
    } catch {
      throw new RouteError(404, 'This chat history is unavailable.');
    }
  }
  if (!reply || reply.type !== 'request_stream_events.ok' || reply.stream_id !== identity.streamId
      || reply.session_generation !== identity.generation || !Array.isArray(reply.events)) {
    throw new RouteError(404, 'This chat history is unavailable.');
  }
  const event = reply.events.find(item => Number(item?.daemon_seq) === identity.seq);
  const kind = String(event?.kind || '').toUpperCase();
  if (!event || (event.stream_id !== undefined && event.stream_id !== identity.streamId)
      || !['ASSIST', 'ASSIST_TEXT', 'TELL'].includes(kind)
      || typeof event.text !== 'string') {
    throw new RouteError(404, 'This message is unavailable.');
  }
  const hostId = displayedAuthorHost(event, kind, reply, identity);
  if (!hostId) throw new RouteError(404, 'This file origin is unavailable.');
  if (!eventInterpreterPromise) {
    eventInterpreterPromise = import('../pentacle-chat-core/src/services/pentacleEventInterpreter.ts');
  }
  const { interpretPentacleEvent } = await eventInterpreterPromise;
  const interpreted = interpretPentacleEvent(event);
  const display = buildWebTranscriptDisplayBody({
    kind,
    text: String(interpreted.text || '').trim(),
    eventCase: interpreted.caseId,
    laneUpdate: laneUpdateFromEvent(event),
    displayRule: interpreted.displayRule,
    tone: interpreted.tone,
    isUser: interpreted.tone === 'user',
    hidden: interpreted.hidden,
    disclosureText: interpreted.disclosure?.expandedText,
  });
  const matched = display.localFileActions.find(action => action.href === identity.target);
  if (!matched) throw new RouteError(404, 'This file link is unavailable.');
  return { event, hostId, filePath: matched.destination, mount: matched.mount };
}

function parseCsv(buffer) {
  let text;
  try { text = new TextDecoder('utf-8', { fatal: true }).decode(buffer); }
  catch { return { ok: false, reason: 'malformed' }; }
  if (text.charCodeAt(0) === 0xfeff) text = text.slice(1);
  const rows = [];
  let row = [], value = '', quoted = false, afterQuote = false, truncated = false, cells = 0;
  const finishField = () => { row.push(value); value = ''; afterQuote = false; };
  const finishRow = () => {
    finishField();
    if (row.length > 1 || row[0] !== '') {
      if (row.length > MAX_CSV_COLUMNS) return false;
      cells += row.length;
      if (rows.length < MAX_CSV_ROWS && cells <= MAX_CSV_CELLS) rows.push(row);
      else truncated = true;
    }
    row = [];
    return true;
  };
  for (let i = 0; i < text.length; i++) {
    const char = text[i];
    if (quoted) {
      if (char === '"' && text[i + 1] === '"') { value += '"'; i++; }
      else if (char === '"') { quoted = false; afterQuote = true; }
      else value += char;
      continue;
    }
    if (afterQuote) {
      if (char === ',') { finishField(); continue; }
      if (char === '\n' || char === '\r') {
        if (char === '\r' && text[i + 1] === '\n') i++;
        if (!finishRow()) return { ok: false, reason: 'too_large' };
        if (truncated) break;
        continue;
      }
      return { ok: false, reason: 'malformed' };
    }
    if (char === '"') {
      if (value.length !== 0) return { ok: false, reason: 'malformed' };
      quoted = true;
      continue;
    }
    if (char === ',') { finishField(); continue; }
    if (char === '\n' || char === '\r') {
      if (char === '\r' && text[i + 1] === '\n') i++;
      if (!finishRow()) return { ok: false, reason: 'too_large' };
      if (truncated) break;
      continue;
    }
    value += char;
  }
  if (quoted) return { ok: false, reason: 'malformed' };
  if (!truncated && (value.length || row.length || afterQuote)) {
    if (!finishRow()) return { ok: false, reason: 'too_large' };
  }
  if (!rows.length) return { ok: false, reason: 'malformed' };
  return { ok: true, headers: rows[0], rows: rows.slice(1), truncated };
}

function runXlsxPreview(buffer, { spawnProcess = spawn, signal } = {}) {
  return new Promise((resolve, reject) => {
    let child;
    try { child = spawnProcess('python3', [XLSX_PREVIEW_SCRIPT], { stdio: ['pipe', 'pipe', 'pipe'], windowsHide: true }); }
    catch { resolve({ ok: false, reason: 'unavailable' }); return; }
    child.stderr?.resume();
    child.stdin?.on('error', () => {});
    let output = Buffer.alloc(0), settled = false;
    const finish = (fn, value) => { if (settled) return; settled = true; clearTimeout(timer); signal?.removeEventListener('abort', abort); fn(value); };
    const abort = () => { child.kill('SIGTERM'); finish(reject, new RouteError(499, 'Request canceled.')); };
    const timer = setTimeout(() => { child.kill('SIGKILL'); finish(resolve, { ok: false, reason: 'unavailable' }); }, 3000);
    timer.unref?.();
    signal?.addEventListener('abort', abort, { once: true });
    child.once('error', () => finish(resolve, { ok: false, reason: 'unavailable' }));
    child.stdout.on('data', chunk => {
      output = Buffer.concat([output, chunk]);
      if (output.length > MAX_XLSX_PREVIEW_OUTPUT) { child.kill('SIGKILL'); finish(resolve, { ok: false, reason: 'too_large' }); }
    });
    child.once('close', code => {
      if (settled) return;
      if (code !== 0) { finish(resolve, { ok: false, reason: 'unavailable' }); return; }
      try { finish(resolve, JSON.parse(output.toString('utf8'))); }
      catch { finish(resolve, { ok: false, reason: 'malformed' }); }
    });
    if (signal?.aborted) { abort(); return; }
    child.stdin.end(buffer);
  });
}

function renderDownloadHref(identity) {
  const query = new URLSearchParams({
    stream_id: identity.streamId,
    generation: identity.generation,
    seq: String(identity.seq),
    target: identity.target,
    mode: 'download',
  });
  return `${ROUTE}?${query.toString()}`;
}

function renderRetryHref(identity) {
  const href = renderDownloadHref(identity);
  return href.replace(/mode=download$/, `mode=${identity.mode === 'download' ? 'download' : 'preview'}`);
}

function renderPage(identity, fileName, content, notice = '') {
  const validIdentity = identity && typeof identity.streamId === 'string' && identity.streamId.includes(':')
    && typeof identity.generation === 'string' && identity.generation.length > 0
    && Number.isSafeInteger(identity.seq) && identity.seq > 0
    && typeof identity.target === 'string' && identity.target.length > 0;
  const download = validIdentity ? `<a class="download" href="${escapeHtml(renderDownloadHref(identity))}" download>Download original</a>` : '';
  const retry = validIdentity && notice
    ? `<a class="download" href="${escapeHtml(renderRetryHref(identity))}">Retry</a>` : '';
  return `<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">`
    + `<title>${escapeHtml(fileName)} · Pentacle file</title><style>
      :root{color-scheme:light dark;font:14px system-ui,sans-serif}body{margin:0;padding:24px;background:Canvas;color:CanvasText}
      main{max-width:1200px;margin:auto}header{display:flex;align-items:center;justify-content:space-between;gap:16px;flex-wrap:wrap;margin-bottom:18px}
      h1{font-size:20px;margin:0;overflow-wrap:anywhere}.actions{display:flex;gap:8px;flex-wrap:wrap}.download{border:1px solid #888;border-radius:7px;padding:8px 12px;color:inherit;text-decoration:none}
      .notice{padding:12px;border:1px solid #888;border-radius:7px;margin:12px 0}.sheet-tabs{display:block;overflow:auto;border-bottom:1px solid #888;margin:0 0 12px;white-space:nowrap}
      .sheet-tabs label{display:inline-block;padding:8px 11px;cursor:pointer;border-bottom:2px solid transparent}.sheet-tabs input{position:absolute;opacity:0;pointer-events:none}
      .sheet-tabs input:checked+label{font-weight:700;border-color:#4b91ff}.sheet-pane{display:none}
      __SHEET_RULES__
      table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}th,td{border:1px solid #888;padding:6px 8px;text-align:left;vertical-align:top;white-space:pre-wrap;overflow-wrap:anywhere}
      th{position:sticky;top:0;background:Canvas}tbody th{white-space:nowrap} .table-wrap{overflow:auto;max-height:75vh}
    </style></head><body><main><header><h1>${escapeHtml(fileName)}</h1><div class="actions">${retry}${download}</div></header>`
    + (notice ? `<div class="notice" role="status">${escapeHtml(notice)}</div>` : '') + content + `</main></body></html>`;
}

function sheetCss(count) {
  let rules = '';
  for (let i = 0; i < count; i++) rules += `.sheet-radio[data-sheet="${i}"]:checked~.sheet-panes .sheet-pane[data-index="${i}"]{display:block}\n`;
  return rules;
}

function renderCsvPreview(result) {
  if (!result.ok) return { content: '', notice: result.reason === 'too_large'
    ? 'This file is too large to preview. Download the original.' : 'This CSV could not be previewed. Download the original.' };
  // Records wider than the header keep their extra cells under blank headings.
  const width = Math.max(result.headers.length, ...result.rows.map(row => row.length));
  const columns = Array.from({ length: width }, (_value, index) => index);
  const headers = columns.map(index => `<th scope="col">${escapeHtml(result.headers[index] ?? '')}</th>`).join('');
  const rows = result.rows.map(row => `<tr>${columns.map(index => `<td>${escapeHtml(row[index] ?? '')}</td>`).join('')}</tr>`).join('');
  const table = `<div class="table-wrap"><table><thead><tr>${headers}</tr></thead><tbody>${rows}</tbody></table></div>`;
  const notice = result.truncated ? 'Preview reached its row limit. Download the original for the remaining rows.' : '';
  return { content: table, notice };
}

function renderXlsxPreview(result) {
  if (!result?.ok || !Array.isArray(result.sheets) || !result.sheets.length) return { content: '', notice:
    result?.reason === 'too_large' ? 'This workbook is too large to preview. Download the original.'
      : 'This workbook could not be previewed. Download the original.' };
  const start = Math.max(0, result.sheets.findIndex(sheet => sheet.name === result.startSheet));
  let controls = '', panes = '';
  for (let index = 0; index < result.sheets.length; index++) {
    const sheet = result.sheets[index];
    controls += `<input class="sheet-radio" type="radio" name="sheet" id="sheet-${index}" data-sheet="${index}"${index === start ? ' checked' : ''}><label for="sheet-${index}">${escapeHtml(sheet.name)}</label>`;
    const rows = (sheet.rows || []).map(row => (row.cells || []).map(cell => `<tr><th scope="row">${escapeHtml(cell.ref)}</th><td>${escapeHtml(cell.value)}</td></tr>`).join('')).join('');
    const table = `<div class="table-wrap"><table><thead><tr><th scope="col">Cell</th><th scope="col">Value</th></tr></thead><tbody>${rows}</tbody></table></div>`;
    panes += `<section class="sheet-pane" data-index="${index}" aria-label="${escapeHtml(sheet.name)}">${table}</section>`;
  }
  const content = `<div class="sheet-tabs">${controls}<div class="sheet-panes">${panes}</div></div>`;
  const notice = result.truncated ? 'Preview reached its cell limit. Download the original for the remaining cells.' : '';
  return { content, notice, sheetCount: result.sheets.length };
}

function statusFor(error) {
  if (error instanceof RouteError) return error.status;
  if (!(error instanceof FileReadError)) return 500;
  if (error.code === 'not_found') return 404;
  if (error.code === 'permission_denied') return 403;
  if (error.code === 'not_regular') return 415;
  if (error.code === 'invalid_path') return 400;
  if (error.code === 'origin_unavailable' || error.code === 'transport_unavailable' || error.code === 'drive_unavailable') return 503;
  return 500;
}

function publicReason(error) {
  if (error instanceof RouteError) return error.message;
  if (error instanceof FileReadError) {
    if (error.code === 'not_found') return 'The linked file is not available.';
    if (error.code === 'permission_denied') return 'The Web service account cannot read this file.';
    if (error.code === 'not_regular') return 'Only regular files can be opened.';
    if (error.code === 'origin_unavailable' || error.code === 'transport_unavailable') return 'The source machine is unavailable.';
    if (error.code === 'drive_unavailable') return 'The linked drive is not available on the source machine.';
    if (error.code === 'invalid_path') return 'The linked file path is invalid.';
  }
  return 'The file could not be opened.';
}

function readStreamBuffer(stream, size, maxBytes, signal) {
  return new Promise((resolve, reject) => {
    if (size > maxBytes) { resolve(null); return; }
    const chunks = [];
    let total = 0, done = false;
    const cleanup = () => {
      stream.off('data', onData); stream.off('end', onEnd); stream.off('error', onError);
      signal?.removeEventListener('abort', onAbort);
    };
    const fail = error => { if (done) return; done = true; cleanup(); reject(error); };
    const onData = chunk => {
      const value = Buffer.from(chunk); total += value.length;
      if (total > maxBytes) { fail(new RouteError(413, 'Preview limit exceeded.')); return; }
      chunks.push(value);
    };
    const onEnd = () => {
      if (done) return;
      done = true; cleanup();
      if (total !== size) reject(new RouteError(503, 'The file changed during preview.'));
      else resolve(Buffer.concat(chunks, total));
    };
    const onError = () => fail(new RouteError(503, 'The source read was interrupted.'));
    const onAbort = () => fail(new RouteError(499, 'Request canceled.'));
    stream.on('data', onData); stream.once('end', onEnd); stream.once('error', onError);
    signal?.addEventListener('abort', onAbort, { once: true });
  });
}

function sendDownload(res, reader) {
  return new Promise((resolve, reject) => {
    let ended = false;
    let sent = 0;
    const bounded = new Transform({ highWaterMark: 64 * 1024,
      transform(chunk, _encoding, callback) {
        sent += chunk.length;
        callback(sent <= reader.size ? null : new RouteError(503, 'The file changed during download.'), chunk);
      },
      flush(callback) {
        callback(sent === reader.size ? null : new RouteError(503, 'The file changed during download.'));
      },
    });
    const finish = (fn, value) => {
      if (ended) return;
      ended = true;
      res.off('finish', onFinish); res.off('close', onClose);
      reader.stream.off('error', onStreamError); bounded.off('error', onStreamError);
      fn(value);
    };
    const onFinish = () => finish(resolve);
    const onClose = () => {
      if (!res.writableFinished) {
        bounded.destroy();
        finish(resolve);
      }
    };
    const onStreamError = () => {
      bounded.destroy();
      res.destroy();
      finish(reject, new RouteError(503, 'The source read was interrupted.'));
    };
    res.once('finish', onFinish); res.once('close', onClose); reader.stream.once('error', onStreamError);
    bounded.once('error', onStreamError);
    res.writeHead(200, { ...PRIVATE_HEADERS, 'content-type': 'application/octet-stream',
      'content-disposition': fileNameHeader(reader.basename), 'content-length': String(reader.size) });
    reader.stream.pipe(bounded).pipe(res);
  });
}

function createLocalFileRoute({ CONFIG, chatStreamClient, authorize = () => false, spawnProcess = spawn,
  openReader = openHostFileReader, maxReaders = 8 } = {}) {
  let activeReaders = 0;
  async function handleRequest(req, res) {
    for (const [key, value] of Object.entries(PRIVATE_HEADERS)) res.setHeader(key, value);
    if (!authorize(req)) { sendHtml(res, 401, renderPage({ streamId: '', generation: '', seq: 0, target: '' }, 'File unavailable', '', 'Authentication is required.')); return true; }
    let identity;
    try { identity = parseRequest(req); }
    catch (error) {
      res.setHeader('allow', 'GET');
      sendHtml(res, error instanceof RouteError ? error.status : 400,
        renderPage({ streamId: '', generation: '', seq: 0, target: '' }, 'File unavailable', '', error.message || 'The file link is invalid.'));
      return true;
    }
    if (activeReaders >= maxReaders) {
      sendHtml(res, 429, renderPage(identity, 'File unavailable', '', 'Too many file reads are active. Try again shortly.'));
      return true;
    }
    activeReaders++;
    const aborter = new AbortController();
    const cancelIfClosed = () => { if (!res.writableEnded) aborter.abort(); };
    res.once('close', cancelIfClosed);
    let reader;
    try {
      const { filePath, hostId, mount } = await readDisplayedEvent(chatStreamClient, identity);
      if (aborter.signal.aborted || res.destroyed) return true;
      reader = await openReader(CONFIG, hostId, filePath, { spawnProcess, signal: aborter.signal, mount });
      if (aborter.signal.aborted || res.destroyed) return true;
      if (identity.mode === 'download') {
        await sendDownload(res, reader);
        return true;
      }
      const ext = path.extname(reader.basename).toLowerCase();
      const max = ext === '.csv' ? MAX_CSV_PREVIEW_BYTES : ext === '.xlsx' ? MAX_XLSX_PREVIEW_BYTES : 0;
      if (!max) {
        const name = reader.basename;
        sendHtml(res, 200, renderPage(identity, name, '', 'Preview is not available for this file. Download the original.'));
        return true;
      }
      if (reader.size > max) {
        const name = reader.basename;
        const label = ext === '.csv' ? 'This CSV is too large to preview.' : 'This workbook is too large to preview.';
        sendHtml(res, 200, renderPage(identity, name, '', `${label} Download the original.`));
        return true;
      }
      const name = reader.basename;
      const buffer = await readStreamBuffer(reader.stream, reader.size, max, aborter.signal);
      if (!buffer) {
        sendHtml(res, 200, renderPage(identity, name, '', 'Preview limit exceeded. Download the original.'));
        return true;
      }
      const result = ext === '.csv' ? parseCsv(buffer) : await runXlsxPreview(buffer, { spawnProcess, signal: aborter.signal });
      const rendered = ext === '.csv' ? renderCsvPreview(result) : renderXlsxPreview(result);
      let page = renderPage(identity, name, rendered.content, rendered.notice)
        .replace('__SHEET_RULES__', rendered.sheetCount ? sheetCss(rendered.sheetCount) : '');
      sendHtml(res, 200, page);
      return true;
    } catch (error) {
      if (res.destroyed || error?.status === 499) return true;
      const status = statusFor(error);
      sendHtml(res, status, renderPage(identity, 'File unavailable', '', publicReason(error)));
      return true;
    } finally {
      res.off('close', cancelIfClosed);
      try {
        if (reader) await reader.close();
      } finally {
        activeReaders--;
      }
    }
  }
  function handle(req, res, urlPath) {
    if (urlPath !== ROUTE) return false;
    void handleRequest(req, res);
    return true;
  }
  return { handle, get activeReaders() { return activeReaders; } };
}

module.exports = {
  ROUTE, createLocalFileRoute, fileNameHeader, parseCsv, readDisplayedEvent,
  renderCsvPreview, renderXlsxPreview, MAX_CSV_PREVIEW_BYTES, MAX_XLSX_PREVIEW_BYTES,
};
