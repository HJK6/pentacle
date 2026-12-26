'use strict';
const fs = require('node:fs');
const path = require('node:path');
const { spawn } = require('node:child_process');
const R = require('./design_record.cjs');
const L = require('./design_library.cjs');
const { projectStyles, checkText } = require('./design_styles.cjs');
const { sha256, digests, readDocument } = require('./design_documents.cjs');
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
async function chromium(screen, probe, launch) {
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
    if (screen.themes) {
      const style = await cdp.send('Runtime.evaluate', {
        contextId: world.executionContextId, awaitPromise: true, returnByValue: true,
        expression: ' (' + checkText + ')(' + JSON.stringify(screen.themes) + ',' + Boolean(screen.newView || screen.wasTagged) + ')',
      });
      if (style.exceptionDetails) throw new Error('could not check text styles');
      const value = style.result.value;
      if (value?.warning) screen.styleWarning = value.warning;
      else if (value !== null) throw new Error(value || 'could not check text styles');
    }
    R.assertClean(session);
    return result.result.value;
  } catch (error) { throw new Error(`${screen.id}: ${error.message}`); }
  finally { if (session) await session.context.close(); }
}
// The WebKit bridge stops at the first screen it cannot measure and prints nothing for
// the others, so the screens before and after the one it names are measured again.
async function webkitEach(screens, measure, failed) {
  if (!screens.length) return {};
  try { return await measure(screens); } catch (error) {
    const lines = error.message.split('\n');
    const at = screens.findIndex(({ id }) => lines.some(line => line.includes(`WKWebView ${id}: `) || line.endsWith(`WKWebView timed out: ${id}`)));
    if (at < 0) throw error;
    failed(screens[at], error);
    return { ...await webkitEach(screens.slice(0, at), measure, failed), ...await webkitEach(screens.slice(at + 1), measure, failed) };
  }
}
// One edge entry is [element path, left, right].
const valid = edge => Array.isArray(edge) && edge.length === 3 && edge.slice(1).every(Number.isFinite);
const distance = (a, b) => Math.max(Math.abs(a[1] - b[1]), Math.abs(a[2] - b[2]));
function compareEdges(id, a, b) {
  const paired = Array.isArray(b) && a.length === b.length;
  const at = paired ? a.findIndex((edge, i) => !valid(edge) || !valid(b[i]) || edge[0] !== b[i][0] || distance(edge, b[i]) > 2) : 0;
  if (at < 0) return null;
  const first = paired ? `${id}: content edges differ between Chrome and WKWebView at ${a[at][0]} (${a[at].slice(1)} vs ${b[at]?.slice(1)})`
    : `${id}: content edge correspondence differs between Chrome and WKWebView`;
  // An element that only one engine lays out counts as differing and has no distance.
  const others = new Map((Array.isArray(b) ? b : []).filter(valid).map(edge => [edge[0], edge]));
  let edges = 0, max_px = null;
  for (const edge of a.filter(valid)) {
    const other = others.get(edge[0]);
    others.delete(edge[0]);
    const px = other && distance(edge, other);
    if (px <= 2) continue;
    edges++;
    if (other) max_px = Math.max(max_px, px);
  }
  return { first, edges: edges + others.size, max_px };
}
// One result per screen, in order: { id, size, error } or { id, size, difference }, where
// difference is null within the limit. Without keepGoing the first error is thrown.
async function measureScreens(screens, { launch, keepGoing = false, chrome = chromium, wk = webkit }) {
  const probe = fs.readFileSync(probeFile, 'utf8'), edges = new Map(), errors = new Map();
  const failed = (screen, error) => { if (!keepGoing) throw error; errors.set(screen.id, error.message); };
  for (const screen of screens) {
    try { edges.set(screen.id, await chrome(screen, probe, launch)); } catch (error) { failed(screen, error); }
  }
  const others = await webkitEach(screens.filter(({ id }) => edges.has(id)), pending => wk(pending, probe), failed);
  return screens.map(({ id, size }) => errors.has(id) ? { id, size, error: errors.get(id) } : { id, size, difference: compareEdges(id, edges.get(id), others[id]) });
}
async function checkScreens(screens, options) {
  for (const { difference } of await measureScreens(screens, options)) if (difference) throw new Error(difference.first);
}
// `revision` is a fresh, still plain staging folder or a verified record { dir, manifest }.
// A finished revision given as a folder is verified first. A verified page or part is
// read only at the size verification listed.
function openRevision(revision) {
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
  // A compact revision stores the page without its shared payloads.
  return { manifest, page: view => readDocument(manifest, view.prepared, read) };
}
const layout = view => ({ size: L.viewport(view.viewport), selector: view.ready_selector || 'body' });
async function withBrowser(use) {
  let browser;
  const launch = async () => {
    if (!browser?.isConnected()) browser = await require('playwright').chromium.launch(R.launchOptions());
    return browser;
  };
  try { return await use(launch); }
  finally { if (browser) await browser.close(); }
}
// Only a previously untagged screen can keep the legacy exemption. A CSS
// selector in the old stylesheet alone does not count as a tagged part.
function hasRole(html) {
  const { JSDOM } = require('jsdom');
  const { window } = new JSDOM(html);
  try { return Boolean(window.document.querySelector('[data-design-role]')); }
  finally { window.close(); }
}

async function checkRevision(revision, selected, check = checkScreens) {
  const { manifest, page } = openRevision(revision);
  const current = new Map((selected?.manifest?.views || []).map(view => [view.id, view]));
  const hashes = selected?.manifest ? digests(selected.manifest) : new Map();
  const styles = projectStyles(manifest.project_id);
  const previous = styles && selected?.manifest && openRevision(selected);
  const pending = [];
  for (const view of manifest.views) {
    if (!view.prepared) continue;
    const old = current.get(view.id), html = page(view);
    // The capture key names the recorder too, which does not change how a page is laid out.
    if (old?.prepared && (!styles || old.surface === view.surface) && hashes.get(old.prepared) === sha256(html) && L.canonical(layout(old)) === L.canonical(layout(view))) continue;
    const themes = styles && Object.hasOwn(styles, view.surface) && styles[view.surface];
    if (styles && !themes) throw new Error(view.id + ': unknown style surface ' + view.surface);
    const wasTagged = previous && old?.prepared && hasRole(previous.page(old));
    pending.push({ id: view.id, html: html.toString('utf8'), ...layout(view), themes, newView: !old, wasTagged });
  }
  if (pending.length) await withBrowser(launch => check(pending, { launch }));
  const parity = { checked: pending.length, reused: manifest.views.filter(v => v.prepared).length - pending.length };
  const warnings = pending.filter(s => s.styleWarning).map(s => ({ screen: s.id, message: s.styleWarning }));
  if (warnings.length) parity.warnings = warnings;
  return parity;
}
// Every prepared view of one revision, without stopping at a difference. Reads only.
async function listDifferences(revision, engines = {}) {
  const { manifest, page } = openRevision(revision);
  const screens = manifest.views.filter(view => view.prepared).map(view => ({ id: view.id, html: page(view).toString('utf8'), ...layout(view) }));
  const results = await withBrowser(async launch => {
    const options = { launch, ...engines, keepGoing: true };
    // A browser that cannot start is a run that failed, not a failure of every view.
    if (screens.length) await options.launch();
    return measureScreens(screens, options);
  });
  const failed = results.filter(r => r.error).map(({ id, error }) => ({ id, error }));
  return {
    revision_id: manifest.revision_id ?? null, views: manifest.views.length, measured: results.length - failed.length,
    differing: results.filter(r => r.difference).map(({ id, size, difference }) => ({ id, viewport: size, ...difference })),
    failed,
  };
}
module.exports = { checkScreens, checkRevision, listDifferences };
