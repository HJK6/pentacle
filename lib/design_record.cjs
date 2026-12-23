'use strict';

const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { execFileSync } = require('node:child_process');
const { chromium } = require('playwright');
const { headlessChromeArgs } = require('../test/e2e/lib/chrome_launch.cjs');
const { sha256, canonical, readJson, atomicJson, contained, hashFile, viewport, profileIdentity, inputIdentity, captureKey, refuseIncompleteViews } = require('./design_library.cjs');

// System Chrome 158 and 159 crash during capture, so capture uses one pinned build.
const PINNED_BROWSER = {
  version: '153.0.8010.12', revision: '1243', installer: 'playwright@1.63.0',
  builds: {
    'darwin-arm64': { executable: ['chrome-mac-arm64', 'Google Chrome for Testing.app', 'Contents', 'MacOS', 'Google Chrome for Testing'], sha256: '8319963f6625accf51c0dd4f55091ceaf9f09ed39e7a52fed4fae12b2a6b668a' },
  },
};
function pinnedBrowser(platform = `${process.platform}-${process.arch}`) {
  const { version, revision, installer, builds } = PINNED_BROWSER, build = builds[platform];
  const override = `set PENTACLE_CHROME to a Chrome for Testing ${version} executable`;
  if (!build) throw new Error(`No pinned capture browser is recorded for ${platform}; ${override}.`);
  const cache = process.env.PLAYWRIGHT_BROWSERS_PATH || path.join(os.homedir(), 'Library', 'Caches', 'ms-playwright');
  const file = path.join(cache, `chromium-${revision}`, ...build.executable);
  if (!fs.existsSync(file)) throw new Error(`The pinned capture browser (Chrome for Testing ${version}) is missing at ${file}. Install it with \`npx ${installer} install chromium\`, or ${override}.`);
  const refuse = why => { throw new Error(`The browser at ${file} ${why}. Reinstall it with \`npx ${installer} install --force chromium\`.`); };
  if (sha256(fs.readFileSync(file)) !== build.sha256) refuse('is not the pinned build: its SHA-256 does not match');
  if (!execFileSync(file, ['--version'], { encoding: 'utf8', timeout: 30000 }).includes(version)) refuse(`reports a different version than ${version}`);
  return file;
}
function launchOptions() {
  const executablePath = process.env.PENTACLE_CHROME || pinnedBrowser();
  return { headless: true, chromiumSandbox: true, args: headlessChromeArgs([], { playwright: true }), executablePath };
}
function executableHash(command) {
  const file = command.includes(path.sep) ? command : execFileSync('which', [command], { encoding: 'utf8' }).trim();
  return sha256(fs.readFileSync(file));
}
async function captureProfile(browserVersion) {
  let browser;
  try {
    if (!browserVersion) { browser = await chromium.launch(launchOptions()); browserVersion = browser.version(); }
    const ffmpeg = process.env.PENTACLE_FFMPEG || 'ffmpeg';
    return { browser: browserVersion, browser_sha256: executableHash(launchOptions().executablePath), ffmpeg: execFileSync(ffmpeg, ['-version'], { encoding: 'utf8', timeout: 10000 }).split('\n')[0], ffmpeg_sha256: executableHash(ffmpeg), launch_sha256: sha256(fs.readFileSync(require.resolve('../test/e2e/lib/chrome_launch.cjs'))) };
  } finally { if (browser) await browser.close(); }
}
async function openPrepared(browser, { html, size, videoDir }) {
  const context = await browser.newContext({ viewport: size, offline: true, serviceWorkers: 'block', ...(videoDir ? { recordVideo: { dir: videoDir, size } } : {}) });
  const page = await context.newPage(), requests = [], errors = [];
  page.on('pageerror', e => errors.push(e.stack || e.message));
  context.on('request', r => requests.push(r.url()));
  // Interception is an assertion aid, not the prototype's network boundary.
  // Prepared source/CSP must avoid every request even without this abort.
  await context.route('**/*', route => route.abort());
  await page.setContent('<!doctype html><html><head><style>html,body{margin:0;width:100%;height:100%;overflow:hidden}iframe{width:100%;height:100%;border:0;display:block}</style></head><body><iframe sandbox="allow-scripts" referrerpolicy="no-referrer" title="Offline design"></iframe></body></html>');
  await page.locator('iframe').evaluate((frame, source) => { frame.srcdoc = source; }, html);
  const frame = page.frameLocator('iframe');
  await frame.locator('body').waitFor();
  return { context, page, frame, requests, errors };
}
async function ready(session, selector = 'body') {
  assertClean(session);
  await session.frame.locator(selector).first().waitFor({ state: 'visible', timeout: 15000 });
  await session.frame.locator('body').evaluate(async () => {
    await document.fonts.ready;
    await Promise.all([...document.images].map(async image => { if (image.getAttribute('src')) await image.decode(); }));
  });
  if (session.requests.length) throw new Error('offline page attempted network: ' + session.requests[0]);
  if (session.errors.length) throw new Error('prototype error: ' + session.errors[0]);
}
function assertClean(session) {
  if (session.requests.length || session.errors.length) throw new Error('prototype validation failed: ' + [...session.requests, ...session.errors].join('; '));
}
function binding(manifest, item, browserVersion, size) {
  return { input_id: manifest.input_id, preparation_hash: sha256(canonical(profileIdentity(manifest.profile))), browser_hash: manifest.profile.capture.browser_sha256, browser: browserVersion, viewport_hash: sha256(canonical(size)), flow_hash: sha256(canonical(item.steps || [])) };
}
async function step(frame, action) {
  if (action.action === 'wait') return new Promise(resolve => setTimeout(resolve, action.ms));
  const locator = frame.locator(action.selector);
  if (action.action === 'click') await locator.click({ timeout: 10000 });
  else if (action.action === 'fill') await locator.fill(action.value, { timeout: 10000 });
  else {
    await locator.waitFor({ state: action.visible === false ? 'hidden' : 'visible', timeout: 10000 });
    if (action.text !== undefined) {
      const text = await locator.innerText();
      if (!text.includes(action.text)) throw new Error(`${action.name}: expected text ${action.text}`);
    }
    if (action.attribute) {
      if (await locator.getAttribute(action.attribute) !== action.value) throw new Error(`${action.name}: attribute assertion failed`);
    }
  }
}
function probeVideo(file, size) {
  const raw = execFileSync(process.env.PENTACLE_FFPROBE || 'ffprobe', ['-v', 'error', '-select_streams', 'v:0', '-show_entries', 'stream=codec_name,pix_fmt,width,height:format=duration', '-of', 'json', file], { encoding: 'utf8', timeout: 30000 });
  const info = JSON.parse(raw), video = info.streams?.[0];
  if (video?.codec_name !== 'h264' || video?.pix_fmt !== 'yuv420p' || video?.width !== size.width || video?.height !== size.height || !(Number(info.format?.duration) > 0)) throw new Error('recording codec/duration/dimensions invalid');
  return info;
}
async function captureView({ launch, html, size, selector, file }) {
  const session = await openPrepared(await launch(), { html, size });
  try {
    await ready(session, selector);
    // Two animation frames plus real settling time avoid a screenshot of
    // the initial React mount. Animation timing is never sped up.
    await session.frame.locator('body').evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    await session.page.screenshot({ path: file });
    assertClean(session);
  } finally { await session.context.close(); }
}
// Pictures recorded by a retained revision, newest first, by capture key. A file
// that no longer matches its manifest entry is never offered.
function reusablePictures(retained) {
  const pictures = new Map();
  for (const { dir, manifest } of retained) {
    if (!manifest.complete) continue;
    for (const view of manifest.views) {
      if (view.compatibility?.status === 'incomplete') continue;
      const key = view.generated?.capture_key, shot = view.screenshots?.[0];
      if (!key || !shot || path.extname(shot.path) !== '.png') continue;
      if (!pictures.has(key)) pictures.set(key, []);
      pictures.get(key).push({ dir, manifest, path: shot.path });
    }
  }
  return pictures;
}
function reuse(candidates = [], destination) {
  for (const { dir, manifest, path: rel } of candidates) {
    try {
      const file = contained(dir, rel);
      if (hashFile(file) !== manifest.files.find(f => f.path === rel)?.sha256) continue;
      fs.copyFileSync(file, destination); fs.chmodSync(destination, 0o644);
      return manifest.revision_id;
    } catch { /* an unreadable or substituted picture is captured again */ }
  }
  return null;
}
// A failed screen keeps no prepared page and lists no picture from an earlier capture.
function markFailed(view, reason) {
  for (const key of ['prepared', 'prepared_content_sha256', 'generated', 'screenshots', 'thumbnail']) delete view[key];
  view.compatibility = { status: 'incomplete', reason, fallback: null };
}
// `retained` lists the project's complete, verified revisions, newest first.
// `capture` and `profile` let a caller supply the browser work: without a
// profile the browser is launched to read its version, and it is otherwise
// launched only when a page must be opened.
async function recordRevision(dir, { out = dir, retained = [], capture = captureView, profile } = {}) {
  const manifestFile = path.join(dir, 'manifest.json'), manifest = readJson(manifestFile);
  if (manifest.revision_id) throw new Error('immutable revision; import an editing copy instead');
  // Left in place by a run that is cut off, when the files and the manifest may not match.
  manifest.state = 'recording'; atomicJson(manifestFile, manifest);
  let browser, startFailed = false;
  const launch = async () => {
    try { return browser ??= await chromium.launch(launchOptions()); }
    catch (error) { startFailed = true; throw error; }
  };
  const receipts = [], pictures = reusablePictures(retained);
  try {
    let browserVersion = profile?.browser;
    if (!browserVersion) {
      try { browserVersion = (await launch()).version(); } catch (error) {
        const view = manifest.views.find(v => v.prepared);
        if (!view) throw error;
        markFailed(view, error.message);
        throw new Error(`${view.id}: capture browser did not start: ${error.message}`);
      }
    }
    manifest.profile.recorder_sha256 = sha256(fs.readFileSync(__filename));
    manifest.profile.playwright = require('playwright/package.json').version;
    manifest.profile.capture = profile ?? await captureProfile(browserVersion);
    manifest.input_id = inputIdentity(manifest.provenance, manifest.profile);
    fs.mkdirSync(path.join(dir, 'screenshots'), { recursive: true });
    fs.mkdirSync(path.join(dir, 'videos'), { recursive: true });
    for (const view of manifest.views) {
      if (!view.prepared) continue;
      const size = viewport(view.viewport);
      try {
        const file = `screenshots/${view.id}.png`;
        const key = captureKey(manifest.profile, view, sha256(fs.readFileSync(contained(dir, view.prepared))));
        const reusedFrom = reuse(pictures.get(key), path.join(dir, file));
        if (!reusedFrom) {
          // Captured aside: a failed attempt must not overwrite a picture that was good.
          const aside = fs.mkdtempSync(path.join(dir, 'screenshots', '.capture-')), taken = path.join(aside, `${view.id}.png`);
          try {
            await capture({ launch, html: fs.readFileSync(contained(dir, view.prepared), 'utf8'), size, selector: view.ready_selector || 'body', file: taken });
            fs.renameSync(taken, path.join(dir, file));
          } finally { fs.rmSync(aside, { recursive: true, force: true }); }
        }
        view.screenshots = [{ name: view.title, path: file }];
        view.generated = { ...binding(manifest, view, browserVersion, size), capture_key: key, ...(reusedFrom ? { reused_from: reusedFrom } : {}) };
        if (!view.adaptations?.length) view.compatibility.reason = 'Offline browser capture passed; no network requests or script errors.';
        receipts.push({ item: view.id, status: reusedFrom ? 'reused' : 'captured', ...(reusedFrom ? { reused_from: reusedFrom } : {}), requests: [], errors: [] });
      } catch (error) {
        // Marked before any stop, so a re-recorded revision cannot be published as it was.
        markFailed(view, error.message);
        // A browser that cannot start, or has gone away, cannot capture any later screen either.
        if (startFailed) throw new Error(`${view.id}: capture browser did not start: ${error.message}`);
        if (browser && !browser.isConnected()) throw new Error(`${view.id}: capture browser stopped: ${error.message}`);
        receipts.push({ item: view.id, status: 'incomplete', reason: error.message });
      }
    }
    // Before the flows: a flow on a failed screen would report only that it cannot run.
    refuseIncompleteViews(manifest);
    for (const flow of manifest.flows) {
      let aside;
      try {
        const view = manifest.views.find(v => v.entry === flow.entry && v.prepared);
        if (!view) throw new Error(`${flow.id}: flow entry is not offline interactive`);
        const size = viewport(flow.viewport || view.viewport);
        if (size.width % 2 || size.height % 2) throw new Error(`${flow.id}: H.264 viewport dimensions must be even`);
        // Recorded aside: a failed attempt leaves the files of an earlier one as they were.
        aside = fs.mkdtempSync(path.join(dir, 'videos', '.record-'));
        const at = rel => path.join(aside, path.basename(rel));
        const session = await openPrepared(await launch(), { html: fs.readFileSync(contained(dir, view.prepared), 'utf8'), size, videoDir: aside });
        const video = session.page.video(), screenshots = [], hashes = new Set();
        try {
          await ready(session, view.ready_selector || 'body');
          const initial = `screenshots/${flow.id}-00.png`;
          await session.page.screenshot({ path: at(initial) });
          screenshots.push({ name: 'Initial state', path: initial }); hashes.add(sha256(fs.readFileSync(at(initial))));
          for (const [index, action] of flow.steps.entries()) {
            await step(session.frame, action); await ready(session);
            if (action.action !== 'wait') {
              const file = `screenshots/${flow.id}-${String(index + 1).padStart(2, '0')}.png`;
              await session.page.screenshot({ path: at(file) });
              screenshots.push({ name: action.name, path: file }); hashes.add(sha256(fs.readFileSync(at(file))));
            }
          }
          assertClean(session);
          if (hashes.size < 2 || !flow.steps.some(s => s.action === 'assert')) throw new Error(`${flow.id}: no asserted visible state transition`);
          // Keep the final state visible in the real-time recording.
          await session.page.waitForTimeout(600);
        } finally { await session.context.close(); }
        const raw = await video.path(), recording = `videos/${flow.id}.webm`, mp4 = `videos/${flow.id}.mp4`;
        fs.renameSync(raw, at(recording));
        execFileSync(process.env.PENTACLE_FFMPEG || 'ffmpeg', ['-nostdin', '-v', 'error', '-y', '-i', at(recording), '-an', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-movflags', '+faststart', at(mp4)], { timeout: 120000 });
        const info = probeVideo(at(mp4), size);
        const samples = execFileSync(process.env.PENTACLE_FFMPEG || 'ffmpeg', ['-nostdin', '-v', 'error', '-i', at(mp4), '-vf', 'fps=2,scale=64:64', '-f', 'framemd5', '-'], { encoding: 'utf8', timeout: 30000 });
        const frameHashes = new Set(samples.split('\n').filter(line => line && !line.startsWith('#')).map(line => line.split(',').at(-1).trim()));
        if (frameHashes.size < 2) throw new Error(`${flow.id}: video contains no observable frame changes`);
        for (const rel of [recording, mp4, ...screenshots.map(shot => shot.path)]) fs.renameSync(at(rel), path.join(dir, rel));
        Object.assign(flow, { video: mp4, recording, screenshots, generated: binding(manifest, flow, browserVersion, size), media_info: info, compatibility: { status: view.compatibility.status, reason: view.compatibility.reason } });
        receipts.push({ item: flow.id, status: 'recorded', distinct_sample_frames: frameHashes.size, requests: [], errors: [] });
      } catch (error) {
        // Marked like a failed screen, so a re-recorded revision cannot be published with the old flow.
        for (const key of ['video', 'recording', 'screenshots', 'generated', 'media_info']) delete flow[key];
        flow.compatibility = { status: 'incomplete', reason: error.message };
        throw error;
      } finally { if (aside) fs.rmSync(aside, { recursive: true, force: true }); }
    }
    manifest.state = 'recorded'; manifest.browser = { version: browserVersion, playwright: require('playwright/package.json').version };
    atomicJson(manifestFile, manifest);
    fs.mkdirSync(out, { recursive: true });
    if (out !== dir) atomicJson(path.join(out, 'recording-receipt.json'), { input_id: manifest.input_id, receipts });
    return manifest;
  } catch (error) {
    manifest.state = 'failed'; manifest.failure = error.message; atomicJson(manifestFile, manifest); throw error;
  } finally { if (browser) await browser.close(); }
}
module.exports = { PINNED_BROWSER, pinnedBrowser, launchOptions, captureProfile, openPrepared, ready, assertClean, step, binding, probeVideo, captureView, recordRevision };
