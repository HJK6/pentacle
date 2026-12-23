'use strict';
const fs = require('node:fs');
const path = require('node:path');
const { spawn } = require('node:child_process');
const R = require('./design_record.cjs');
const L = require('./design_library.cjs');
const { readDocument } = require('./design_documents.cjs');
const probeFile = path.join(__dirname, 'design_parity_probe.js');
const webkitFile = path.join(__dirname, 'design_parity_webkit.swift');

function webkit(screens, probe) {
  return new Promise((resolve, reject) => {
    const child = spawn('/usr/bin/swift', [webkitFile], { stdio: ['pipe', 'pipe', 'pipe'] });
    let out = '', err = '';
    child.stdout.setEncoding('utf8'); child.stderr.setEncoding('utf8');
    child.stdout.on('data', s => out += s); child.stderr.on('data', s => err += s);
    child.on('error', reject);
    child.on('close', code => {
      if (code !== 0) return reject(new Error('WKWebView parity check failed: ' + err.trim()));
      try { resolve(JSON.parse(out)); } catch { reject(new Error('WKWebView returned invalid parity evidence: ' + err.trim())); }
    });
    child.stdin.on('error', () => {});
    child.stdin.end(JSON.stringify({ screens: screens.map(s => ({ id: s.id, html: s.html, selector: s.selector, ...s.size })), probe }));
  });
}
async function checkScreens(screens, { launch }) {
  if (!screens.length) return;
  const probe = fs.readFileSync(probeFile, 'utf8'), chrome = {};
  for (const screen of screens) {
    let session;
    try {
      session = await R.openPrepared(await launch(), screen);
      await R.ready(session, screen.selector);
      const frames = session.page.frames();
      if (frames.length !== 2) throw new Error('expected one sandboxed frame');
      const cdp = await session.context.newCDPSession(frames[1]);
      const tree = await cdp.send('Page.getFrameTree');
      const world = await cdp.send('Page.createIsolatedWorld', { frameId: tree.frameTree.frame.id, worldName: 'pentacle-design-parity' });
      const result = await cdp.send('Runtime.evaluate', { contextId: world.executionContextId, expression: `(${probe})(${JSON.stringify(screen.selector)})`, awaitPromise: true, returnByValue: true });
      if (result.exceptionDetails || !Array.isArray(result.result.value)) throw new Error('Chrome could not measure content edges: ' + (result.exceptionDetails?.text || 'invalid result'));
      chrome[screen.id] = result.result.value;
      R.assertClean(session);
    } catch (error) { throw new Error(`${screen.id}: ${error.message}`); }
    finally { if (session) await session.context.close(); }
  }
  const wk = await webkit(screens, probe);
  for (const screen of screens) {
    const a = chrome[screen.id], b = wk[screen.id];
    if (!Array.isArray(b) || a.length !== b.length) throw new Error(`${screen.id}: content edge correspondence differs between Chrome and WKWebView`);
    for (let i = 0; i < a.length; i++) {
      if (!Array.isArray(a[i]) || a[i].length !== 3 || !Array.isArray(b[i]) || b[i].length !== 3 || a[i][0] !== b[i][0] || ![...a[i].slice(1), ...b[i].slice(1)].every(Number.isFinite) || Math.abs(a[i][1] - b[i][1]) > 2 || Math.abs(a[i][2] - b[i][2]) > 2) throw new Error(`${screen.id}: content edges differ between Chrome and WKWebView at ${a[i][0]} (${a[i].slice(1)} vs ${b[i]?.slice(1)})`);
    }
  }
}
// `revision` is a fresh, still plain staging folder or a verified record { dir, manifest }.
// A finished revision given as a folder is verified first. A verified page or part is
// read only at the size verification listed.
async function checkRevision(revision, selected, check = checkScreens) {
  let dir = revision, manifest;
  if (typeof revision === 'string') {
    manifest = L.readJson(path.join(dir, 'manifest.json'));
    if (manifest.revision_id || manifest.documents) manifest = L.verifyRevision(dir);
  } else ({ dir, manifest } = revision);
  const sizes = manifest.files && new Map(manifest.files.map(f => [f.path, f.size]));
  const read = rel => {
    const fd = fs.openSync(L.contained(dir, rel), 'r');
    try {
      if (sizes && fs.fstatSync(fd).size !== sizes.get(rel)) throw new Error('prepared file changed after verification: ' + rel);
      return fs.readFileSync(fd);
    } finally { fs.closeSync(fd); }
  };
  const current = new Map((selected?.manifest?.views || []).map(view => [view.id, view]));
  const pending = [];
  for (const view of manifest.views) {
    if (!view.prepared) continue;
    const old = current.get(view.id), key = view.generated?.capture_key;
    if (key && old?.prepared && old.generated?.capture_key === key &&
        L.canonical(L.viewport(old.viewport)) === L.canonical(L.viewport(view.viewport))) continue;
    // A compact revision stores the page without its shared payloads.
    const html = readDocument(manifest, view.prepared, read).toString('utf8');
    pending.push({ id: view.id, html, size: L.viewport(view.viewport), selector: view.ready_selector || 'body' });
  }
  let browser;
  const launch = async () => browser ??= await require('playwright').chromium.launch(R.launchOptions());
  try { if (pending.length) await check(pending, { launch }); }
  finally { if (browser) await browser.close(); }
  return { checked: pending.length, reused: manifest.views.filter(v => v.prepared).length - pending.length };
}
module.exports = { checkScreens, checkRevision };
