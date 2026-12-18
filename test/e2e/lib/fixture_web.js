'use strict';

// Isolated renderer for the browser regression suite. Never write fixture
// files into the public dist. Copy the production shell for root scenarios.
const fs = require('node:fs');
const path = require('node:path');
const esbuild = require('esbuild');
const ROOT = path.resolve(__dirname, '../../..');
const { RENDERER, OUT: publicDist, rendererResolvePlugin } = require('../../../scripts/build-web');
const OUT = path.join(RENDERER, 'dist', 'web-fixture');

// Stylesheets index.html pulls from outside renderer/ are copied in beside the
// bundle; the rest are copied from renderer/ under the same relative name.
const EXTERNAL_CSS = {
  '../node_modules/@xterm/xterm/css/xterm.css': 'xterm.css',
};

// Scripts that stay <script src> tags instead of entering the bundle. They are
// already browser-ready IIFEs/UMDs that publish window globals, and a bundler's
// CommonJS wrapper is exactly what breaks them: a UMD sees `module.exports` and
// assigns there instead of to `window`, so globals such as
// `window.PentacleChatCore` would silently never appear. Keeping them external
// preserves their browser-ready global exports.
const EXTERNAL_SCRIPTS = {
  'confirm_dialog.js': 'confirm_dialog.js',
  'dashboards/registry.js': 'dashboards-registry.js',
  'dashboards/catalog_loader.js': 'dashboards-catalog-loader.js',
  'dashboards/report_board.js': 'dashboards-report-board.js',
  'dist/chat_core.bundle.js': 'chat_core.bundle.js',
  'dist/cosmic_tokens.bundle.js': 'cosmic_tokens.bundle.js',
  'dist/cosmic_components.bundle.js': 'cosmic_components.bundle.js',
};

// The bundle takes this tag's place in the document, so everything it contains
// runs exactly where app.js ran.
const BUNDLE_ANCHOR = 'app.js';

function readIndexHtml() {
  return fs.readFileSync(path.join(RENDERER, 'index.html'), 'utf8');
}

/** Every `<script src="…">` in index.html, in document order. */
function scriptSources(html) {
  return [...html.matchAll(/<script\s+src="([^"]+)"\s*>\s*<\/script>/g)].map((m) => m[1]);
}

/** Every `<link rel="stylesheet" href="…">` in index.html, in document order. */
function styleSources(html) {
  return [...html.matchAll(/<link\s+rel="stylesheet"\s+href="([^"]+)"\s*>/g)].map((m) => m[1]);
}

function buildHtml(html) {
  let out = html;
  for (const src of scriptSources(html)) {
    const tag = new RegExp(`[ \\t]*<script\\s+src="${src.replace(/[.*+?^${}()|[\\]\\\\]/g, '\\\\$&')}"\\s*></script>\\n?`);
    if (EXTERNAL_SCRIPTS[src]) out = out.replace(`src="${src}"`, `src="${EXTERNAL_SCRIPTS[src]}"`);
    else if (src === BUNDLE_ANCHOR) out = out.replace(tag, '  <script src="bundle.js"></script>\n');
    else out = out.replace(tag, '');
  }
  for (const [href, local] of Object.entries(EXTERNAL_CSS)) {
    out = out.split(`href="${href}"`).join(`href="${local}"`);
  }
  // Keep asset URLs at the root and preserve document-relative navigation.
  return out.replace(/<(?:script|link)\b[^>]*>/g, tag =>
    tag.replace(/(\b(?:src|href)=")(?![/#?]|[a-z][a-z\d+.-]*:)([^"]+)"/gi, '$1/$2"'))
    .replace('</head>', '  <!--PENTACLE_CONFIG-->\n</head>');
}

function buildAssetPopoutHtml(html) {
  return html.replace('<script src="asset_popout.js"></script>', '<script src="asset-popout.bundle.js"></script>')
    .replace('</head>', '  <!--PENTACLE_CONFIG-->\n</head>');
}

function copyExternalScripts() {
  for (const [src, local] of Object.entries(EXTERNAL_SCRIPTS)) {
    fs.copyFileSync(path.resolve(RENDERER, src), path.join(OUT, local));
  }
}

function copyStyles(html) {
  for (const href of styleSources(html)) {
    const local = EXTERNAL_CSS[href] || href;
    const from = path.resolve(RENDERER, href);
    const to = path.join(OUT, local);
    fs.mkdirSync(path.dirname(to), { recursive: true });
    fs.copyFileSync(from, to);
  }
}

const PREREQ_BUNDLES = [
  ['renderer/src/chat_core_entry.ts', 'renderer/dist/chat_core.bundle.js'],
  ['renderer/src/cosmic_tokens_entry.ts', 'renderer/dist/cosmic_tokens.bundle.js'],
  ['renderer/src/cosmic_components_entry.ts', 'renderer/dist/cosmic_components.bundle.js'],
];

// index.html loads these as plain <script src> tags, so the web bundle can only
// inline them once they exist. Same invocation as the npm build:* scripts.
async function buildPrereqBundles() {
  for (const [entry, outfile] of PREREQ_BUNDLES) {
    await esbuild.build({
      entryPoints: [path.join(ROOT, entry)],
      bundle: true,
      format: 'iife',
      target: 'chrome134',
      outfile: path.join(ROOT, outfile),
      logLevel: 'warning',
    });
  }
}

async function build({ minify = false } = {}) {
  await buildPrereqBundles();
  fs.rmSync(OUT, { recursive: true, force: true });
  fs.cpSync(publicDist, OUT, { recursive: true });

  await esbuild.build({
    entryPoints: [path.join(RENDERER, 'web_entry.js')],
    bundle: true,
    format: 'iife',
    target: 'chrome134',
    platform: 'browser',
    outfile: path.join(OUT, 'bundle.js'),
    sourcemap: true,
    minify,
    // The renderer's only Node dependencies. Everything else it requires is
    // already browser-safe (xterm, the renderer modules, main/mic-url).
    alias: {
      path: path.join(RENDERER, 'shims', 'path.js'),
    },
    plugins: [rendererResolvePlugin()],
    define: {
      // app.js does `path.join(__dirname, '..')` purely to locate the config
      // root; the shimmed loader ignores the argument.
      __dirname: '"/"',
      __filename: '"/web_entry.js"',
    },
    loader: { '.png': 'dataurl', '.svg': 'dataurl', '.woff': 'dataurl', '.woff2': 'dataurl', '.ttf': 'dataurl' },
    logLevel: 'info',
  });

  await esbuild.build({
    entryPoints: [path.join(RENDERER, 'asset_popout_web_entry.js')],
    bundle: true,
    format: 'iife',
    target: 'chrome134',
    platform: 'browser',
    outfile: path.join(OUT, 'asset-popout.bundle.js'),
    sourcemap: true,
    minify,
    logLevel: 'info',
  });

  const html = readIndexHtml();
  fs.writeFileSync(path.join(OUT, 'fixture.html'), buildHtml(html));
  fs.writeFileSync(path.join(OUT, 'asset-popout.html'), buildAssetPopoutHtml(
    fs.readFileSync(path.join(RENDERER, 'asset_popout.html'), 'utf8')));
  copyExternalScripts();
  copyStyles(html);
  fs.copyFileSync(path.join(RENDERER, 'chat_popout.css'), path.join(OUT, 'chat_popout.css'));

  // Fonts and images referenced from the copied stylesheets by relative URL.
  for (const dir of ['fonts', 'assets', 'img']) {
    const from = path.join(RENDERER, dir);
    if (fs.existsSync(from)) fs.cpSync(from, path.join(OUT, dir), { recursive: true });
  }
}

const { freezeWebDist } = require('../../../server/web_build_id');
const snapshot = () => freezeWebDist(OUT, () => true);
async function main(argv) {
  await build();
  return require('../../../server').main(argv, snapshot());
}

module.exports = { main, build, snapshot, scriptSources, styleSources, EXTERNAL_CSS, EXTERNAL_SCRIPTS, BUNDLE_ANCHOR, OUT, RENDERER };

if (require.main === module) {
  // Restarts reuse the exact same fixture bytes as the initial browser run.
  const task = process.argv[2] === '--build' ? build() : require('../../../server').main(process.argv.slice(2), snapshot());
  task.catch(error => { console.error(error); process.exitCode = 1; });
}
