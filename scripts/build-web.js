#!/usr/bin/env node
'use strict';

// Builds the browser bundle for Pentacle web mode (lane 1 of
// spec_pentacle__web_mode_2026_09).
//
//   node scripts/build-web.js            → renderer/dist/web/
//
// The page is DERIVED from renderer/index.html rather than hand-copied, so the
// source page and served page share the same markup, with the <script src>
// tags replaced by the single bundle and the stylesheets rewritten to local copies.

const fs = require('fs');
const path = require('path');
const esbuild = require('esbuild');
const { execFileSync } = require('node:child_process');

const ROOT = path.join(__dirname, '..');
const RENDERER = path.join(ROOT, 'renderer');
const OUT = path.join(RENDERER, 'dist', 'web');
const DAEMON_IDENTITY = JSON.parse(fs.readFileSync(
  path.join(ROOT, 'services', 'chat-stream-v2', 'daemon_identity.json'), 'utf8',
));

function sourceCommit() {
  try {
    const sha = execFileSync('git', ['-C', ROOT, 'rev-parse', 'HEAD'], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'] }).trim();
    if (/^[0-9a-f]{40}$/.test(sha)) return sha;
  } catch (_) { /* An exported release carries build-sha.txt instead. */ }
  try {
    const sha = fs.readFileSync(path.join(ROOT, 'build-sha.txt'), 'utf8').trim();
    if (/^[0-9a-f]{40}$/.test(sha)) return sha;
  } catch (_) { /* An unversioned copy has no source identity. */ }
  return null;
}

// Stylesheets index.html pulls from outside renderer/ are copied in beside the
// bundle; the rest are copied from renderer/ under the same relative name.
const EXTERNAL_CSS = {
  '../node_modules/@xterm/xterm/css/xterm.css': 'xterm.css',
};

// Scripts that stay <script src> tags instead of entering the bundle. They are
// already browser-ready IIFEs/UMDs that publish window globals, and a bundler's
// CommonJS wrapper is exactly what breaks them: a UMD sees `module.exports` and
// assigns there instead of to `window`, so `window.TriforceDashboards` and
// `window.PentacleChatCore` would silently never appear. Keeping them external
// preserves their browser-ready global exports.
const EXTERNAL_SCRIPTS = {
  'confirm_dialog.js': 'confirm_dialog.js',
  '../vendor/dashboard-library/dist/dashboard-library.js': 'dashboard-library.js',
  'dashboards/registry.js': 'dashboards-registry.js',
  'dashboards/demo.js': 'dashboards-demo.js',
  'dashboards/catalog_loader.js': 'dashboards-catalog-loader.js',
  'dashboards/report_board.js': 'dashboards-report-board.js',
  'dist/chat_core.bundle.js': 'chat_core.bundle.js',
  'dist/cosmic_tokens.bundle.js': 'cosmic_tokens.bundle.js',
  'dist/cosmic_components.bundle.js': 'cosmic_components.bundle.js',
};

// The bundle takes this tag's place in the document, so everything it contains
// runs exactly where app.js ran.
const BUNDLE_ANCHOR = 'app.js';

// The host injects the computed config, so `../config-loader` maps to the
// browser shim. esbuild
// cannot infer that from the filesystem, hence the resolve hook.
function rendererResolvePlugin() {
  return {
    name: 'pentacle-renderer-resolve',
    setup(build) {
      build.onResolve({ filter: /[\/]dashboards[\/](catalog_loader|report_board)$/ }, args => ({ path: args.path.endsWith('catalog_loader') ? 'DashboardCatalogLoader' : 'DashboardReportBoard', namespace: 'dashboard-global' }));
      build.onLoad({ filter: /.*/, namespace: 'dashboard-global' }, args => ({ contents: `module.exports = window.${args.path};`, loader: 'js' }));
      build.onResolve({ filter: /(^|\/)config-loader$/ }, () => ({
        path: path.join(RENDERER, 'shims', 'config_loader.js'),
      }));
    },
  };
}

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

// Icons referenced from <link rel="icon"> / apple-touch-icon are copied next to the page.
function copyIcons(html) {
  const refs = [];
  for (const m of html.matchAll(/<link[^>]+rel="(?:icon|apple-touch-icon|manifest)"[^>]+href="([^"]+)"/g)) refs.push(m[1]);
  // A web app manifest lists its own icons; ship those too so the page is installable.
  for (const ref of refs.filter((r) => r.endsWith('.webmanifest'))) {
    const manifest = JSON.parse(fs.readFileSync(path.resolve(RENDERER, ref), 'utf8'));
    for (const icon of manifest.icons || []) refs.push(icon.src);
  }
  for (const m of refs.map((r) => [null, r])) {
    const from = path.resolve(RENDERER, m[1]);
    const to = path.join(OUT, m[1]);
    fs.mkdirSync(path.dirname(to), { recursive: true });
    fs.copyFileSync(from, to);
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
  fs.mkdirSync(OUT, { recursive: true });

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
  await esbuild.build({
    entryPoints: [path.join(RENDERER, 'designs_entry.js')], bundle: true,
    format: 'iife', target: 'es2020', platform: 'browser',
    outfile: path.join(OUT, 'designs.bundle.js'), minify, logLevel: 'warning',
  });
  fs.copyFileSync(path.join(RENDERER, 'designs.html'), path.join(OUT, 'designs.html'));
  fs.writeFileSync(path.join(OUT, 'web.html'), buildHtml(html));
  fs.writeFileSync(path.join(OUT, 'asset-popout.html'), buildAssetPopoutHtml(
    fs.readFileSync(path.join(RENDERER, 'asset_popout.html'), 'utf8')));
  copyExternalScripts();
  copyStyles(html);
  fs.copyFileSync(path.join(RENDERER, 'chat_popout.css'), path.join(OUT, 'chat_popout.css'));
  copyIcons(html);

  // The new shell and dashboard app pages keep their assets under /next/.
  const nextSource = path.join(RENDERER, 'next');
  const nextOut = path.join(OUT, 'next');
  fs.mkdirSync(nextOut, { recursive: true });
  await esbuild.build({
    entryPoints: [path.join(nextSource, 'entry.js')], bundle: true,
    format: 'iife', target: 'chrome134', platform: 'browser',
    outfile: path.join(nextOut, 'bundle.js'), minify,
    plugins: [rendererResolvePlugin()], logLevel: 'info',
  });
  for (const name of ['design', 'forge']) {
    await esbuild.build({
      entryPoints: [path.join(nextSource, name + '-embed-entry.js')], bundle: true,
      format: 'iife', target: 'es2020', platform: 'browser',
      outfile: path.join(nextOut, name + '-embed.bundle.js'), minify, logLevel: 'info',
    });
    fs.copyFileSync(path.join(nextSource, name + '-embed.html'), path.join(nextOut, name + '-embed.html'));
  }
  await esbuild.build({
    entryPoints: [path.join(nextSource, 'model_viewer.js')], bundle: true,
    format: 'iife', globalName: 'PentacleModelViewer', target: 'chrome134',
    banner: { js: '/*!\n' + fs.readFileSync(path.join(ROOT, 'node_modules', 'three', 'LICENSE'), 'utf8').trimEnd() + '\n*/' },
    outfile: path.join(nextOut, 'model-viewer.bundle.js'), minify: true, logLevel: 'info',
  });
  fs.copyFileSync(path.join(nextSource, 'index.html'), path.join(nextOut, 'index.html'));
  for (const file of ['melody.css', 'melody_instrument.css']) {
    fs.copyFileSync(path.join(nextSource, file), path.join(nextOut, file));
  }
  fs.copyFileSync(path.join(nextSource, 'style.css'), path.join(nextOut, 'style.css'));
  fs.copyFileSync(path.join(ROOT, 'node_modules', '@xterm', 'xterm', 'css', 'xterm.css'), path.join(nextOut, 'xterm.css'));
  fs.copyFileSync(path.join(RENDERER, 'dist', 'chat_core.bundle.js'), path.join(nextOut, 'chat_core.bundle.js'));
  fs.cpSync(path.join(nextSource, 'fonts'), path.join(nextOut, 'fonts'), { recursive: true });
  fs.copyFileSync(path.join(nextSource, 'pentacle.png'), path.join(nextOut, 'pentacle.png'));

  // Fonts and images referenced from the copied stylesheets by relative URL.
  for (const dir of ['fonts', 'assets', 'img']) {
    const from = path.join(RENDERER, dir);
    if (fs.existsSync(from)) fs.cpSync(from, path.join(OUT, dir), { recursive: true });
  }

  const metadata = path.join(OUT, 'build-commit.json');
  fs.writeFileSync(metadata + '.tmp', JSON.stringify({
    schema_version: 1,
    build_commit: sourceCommit(),
    daemon_schema_version: DAEMON_IDENTITY.schema_version,
    protocol_version: DAEMON_IDENTITY.protocol_version,
    min_protocol_version: DAEMON_IDENTITY.min_protocol_version,
    max_protocol_version: DAEMON_IDENTITY.max_protocol_version,
  }) + '\n');
  fs.renameSync(metadata + '.tmp', metadata);

  console.log(`[build:web] wrote ${path.relative(ROOT, OUT)}`);
}

module.exports = { build, buildHtml, buildAssetPopoutHtml, scriptSources, styleSources, EXTERNAL_CSS, EXTERNAL_SCRIPTS, BUNDLE_ANCHOR, OUT, RENDERER, PREREQ_BUNDLES };

if (require.main === module) {
  build({ minify: process.argv.includes('--minify') }).catch((e) => {
    console.error(e && e.stack ? e.stack : e);
    process.exit(1);
  });
}
