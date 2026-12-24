'use strict';

// One small WebP per view, made from the view's recorded picture by the pinned
// capture browser. It lives apart from the recorder so the capture keys, which
// hash the recorder, do not change when only thumbnails do.
const fs = require('node:fs');
const path = require('node:path');
const { sha256, canonical, contained, hashFile, readJson, atomicJson, thumbnailSize } = require('./design_library.cjs');

const ENCODER = 'chromium-canvas-webp.v1';
function thumbnailProfile() {
  return { encoder: ENCODER, quality: 0.8, max_width: 640, thumbnailer_sha256: sha256(fs.readFileSync(__filename)) };
}

// The width and height a WebP declares in its header (lossy, lossless or extended).
function webpSize(bytes) {
  if (bytes.length < 30 || bytes.toString('latin1', 0, 4) !== 'RIFF' || bytes.toString('latin1', 8, 12) !== 'WEBP') return null;
  const chunk = bytes.toString('latin1', 12, 16);
  if (chunk === 'VP8 ') return { width: bytes.readUInt16LE(26) & 0x3fff, height: bytes.readUInt16LE(28) & 0x3fff };
  if (chunk === 'VP8L') { const bits = bytes.readUInt32LE(21); return { width: (bits & 0x3fff) + 1, height: ((bits >> 14) & 0x3fff) + 1 }; }
  if (chunk === 'VP8X') return { width: bytes.readUIntLE(24, 3) + 1, height: bytes.readUIntLE(27, 3) + 1 };
  return null;
}

async function makeThumbnail({ launch, png, width, height, settings, file }) {
  const browser = await launch();
  const context = await browser.newContext({ viewport: { width: 64, height: 64 }, offline: true, serviceWorkers: 'block' });
  try {
    const page = await context.newPage();
    await context.route('**/*', route => route.abort());
    await page.setContent('<!doctype html><title>thumbnail</title>');
    const url = await page.evaluate(async ({ source, width, height, quality }) => {
      const image = new Image();
      image.src = source;
      await image.decode();
      const canvas = document.createElement('canvas');
      canvas.width = width; canvas.height = height;
      const context = canvas.getContext('2d');
      context.imageSmoothingEnabled = true;
      context.imageSmoothingQuality = 'high';
      context.drawImage(image, 0, 0, width, height);
      return canvas.toDataURL('image/webp', quality);
    }, { source: 'data:image/png;base64,' + png.toString('base64'), width, height, quality: settings.quality });
    if (!url.startsWith('data:image/webp;base64,')) throw new Error('the browser did not encode WebP');
    const bytes = Buffer.from(url.slice(url.indexOf(',') + 1), 'base64'), size = webpSize(bytes);
    if (size?.width !== width || size?.height !== height) throw new Error('the encoded thumbnail has the wrong size');
    fs.writeFileSync(file, bytes);
  } finally { await context.close(); }
}

// A thumbnail is identified by the picture it shrinks, the encoder settings and
// the browser that encodes it, so an identical one can be copied, not remade.
function thumbnailKey(manifest, pngSha256) {
  return sha256(canonical({ png: pngSha256, settings: manifest.profile.thumbnail, browser_sha256: manifest.profile.capture?.browser_sha256 }));
}
function sourcePicture(view) {
  const shot = view.screenshots?.[0];
  return shot && path.extname(shot.path).toLowerCase() === '.png' ? shot.path : null;
}
function reusableThumbnails(retained) {
  const found = new Map();
  for (const { dir, manifest } of retained) {
    if (!manifest.complete || !manifest.profile?.thumbnail) continue;
    const digests = new Map(manifest.files.map(f => [f.path, f.sha256]));
    for (const view of manifest.views) {
      const source = sourcePicture(view);
      if (view.compatibility?.status === 'incomplete' || !view.thumbnail || !source || !digests.has(source)) continue;
      const key = thumbnailKey(manifest, digests.get(source)) + ':' + view.thumbnail.width + 'x' + view.thumbnail.height;
      if (!found.has(key)) found.set(key, []);
      found.get(key).push({ dir, path: view.thumbnail.path, sha256: digests.get(view.thumbnail.path) });
    }
  }
  return found;
}

// Gives every view with a recorded PNG a thumbnail named in `view.thumbnail`.
// `retained` lists complete, verified revisions, newest first.
async function thumbnailRevision(dir, { retained = [], launch, make = makeThumbnail } = {}) {
  const file = path.join(dir, 'manifest.json'), manifest = readJson(file);
  const settings = manifest.profile.thumbnail;
  const counts = { made: 0, reused: 0 };
  if (!settings) return counts;
  const reusable = reusableThumbnails(retained);
  fs.mkdirSync(path.join(dir, 'thumbnails'), { recursive: true });
  for (const view of manifest.views) {
    delete view.thumbnail;
    const source = sourcePicture(view);
    if (!source) continue;
    const png = fs.readFileSync(contained(dir, source)), size = thumbnailSize(view.viewport);
    const rel = `thumbnails/${view.id}.webp`, destination = path.join(dir, rel);
    const key = thumbnailKey(manifest, sha256(png)) + ':' + size.width + 'x' + size.height;
    fs.rmSync(destination, { force: true });
    let reused = false;
    for (const candidate of reusable.get(key) || []) {
      try {
        const from = contained(candidate.dir, candidate.path);
        if (hashFile(from) !== candidate.sha256) continue;
        fs.copyFileSync(from, destination); fs.chmodSync(destination, 0o644);
        reused = true; break;
      } catch { /* an unreadable or substituted thumbnail is made again */ }
    }
    if (!reused) await make({ launch, png, ...size, settings, file: destination });
    counts[reused ? 'reused' : 'made']++;
    view.thumbnail = { path: rel, ...size };
  }
  atomicJson(file, manifest);
  return counts;
}

module.exports = { thumbnailProfile, thumbnailRevision, makeThumbnail, webpSize };
