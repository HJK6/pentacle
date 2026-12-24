#!/usr/bin/env node
'use strict';

// Build only the public app and its dashboard entry points.
const fs = require('fs');
const path = require('path');
const esbuild = require('esbuild');
const { execFileSync } = require('node:child_process');
const { reportStyles } = require('./report_styles');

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

// Icons referenced from <link rel="icon"> / apple-touch-icon are copied next to the page.
function copyIcons(html) {
  const refs = [];
  for (const m of html.matchAll(/<link[^>]+rel="(?:icon|apple-touch-icon|manifest)"[^>]+href="([^"]+)"/g)) refs.push(m[1].replace(/^\//, ''));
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

async function build({ minify = false } = {}) {
  fs.rmSync(OUT, { recursive: true, force: true });
  fs.mkdirSync(OUT, { recursive: true });
  // The new shell and dashboard app pages keep their assets under /next/.
  const nextSource = path.join(RENDERER, 'next');
  const nextOut = path.join(OUT, 'next');
  fs.mkdirSync(nextOut, { recursive: true });
  // The terminal library loads when a terminal first opens. Its files are named by their own
  // content alone, so most releases keep them and a page opened before one can still load them.
  const terminal = await esbuild.build({
    entryPoints: { terminal: path.join(nextSource, 'terminal_part.js') }, bundle: true,
    format: 'iife', globalName: 'PentacleTerminal', target: 'chrome134', platform: 'browser',
    outdir: nextOut, entryNames: '[name]-[hash]', minify, metafile: true, absWorkingDir: ROOT, logLevel: 'info',
  });
  const terminalFile = ext => JSON.stringify('/next/' + path.basename(Object.keys(terminal.metafile.outputs).find(file => file.endsWith(ext))));
  await esbuild.build({
    entryPoints: [path.join(nextSource, 'entry.js')], bundle: true,
    format: 'iife', target: 'chrome134', platform: 'browser',
    outfile: path.join(nextOut, 'bundle.js'), minify,
    define: { TERMINAL_SCRIPT: terminalFile('.js'), TERMINAL_STYLE: terminalFile('.css') },
    plugins: [rendererResolvePlugin()], logLevel: 'info',
  });
  for (const name of ['design', 'dashboard']) {
    await esbuild.build({
      entryPoints: [path.join(nextSource, name + '-embed-entry.js')], bundle: true,
      format: 'iife', target: 'es2020', platform: 'browser',
      outfile: path.join(nextOut, name + '-embed.bundle.js'), minify, logLevel: 'info',
    });
    fs.copyFileSync(path.join(nextSource, name + '-embed.html'), path.join(nextOut, name + '-embed.html'));
  }
  fs.copyFileSync(path.join(nextSource, 'index.html'), path.join(nextOut, 'index.html'));
  fs.copyFileSync(path.join(nextSource, 'style.css'), path.join(nextOut, 'style.css'));
  fs.writeFileSync(path.join(nextOut, 'report.css'), reportStyles(fs.readFileSync(path.join(RENDERER, 'styles.css'), 'utf8')));
  await esbuild.build({
    entryPoints: [path.join(RENDERER, 'src/chat_core_entry.ts')], bundle: true,
    format: 'iife', target: 'chrome134', outfile: path.join(nextOut, 'chat_core.bundle.js'), minify,
  });
  copyIcons(fs.readFileSync(path.join(nextSource, 'index.html'), 'utf8'));
  fs.cpSync(path.join(nextSource, 'fonts'), path.join(nextOut, 'fonts'), { recursive: true });
  fs.copyFileSync(path.join(nextSource, 'pentacle.png'), path.join(nextOut, 'pentacle.png'));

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

module.exports = { build, OUT, RENDERER, rendererResolvePlugin };

if (require.main === module) {
  build({ minify: process.argv.includes('--minify') }).catch((e) => {
    console.error(e && e.stack ? e.stack : e);
    process.exit(1);
  });
}
