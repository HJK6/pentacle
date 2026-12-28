'use strict';

// Public contract guard for the platform-neutral chat core.
//
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const repoRoot = path.join(__dirname, '..');
const coreRoot = path.join(repoRoot, 'pentacle-chat-core');
const coreSrcRoot = path.join(coreRoot, 'src');

const SKIP_DIR_NAMES = new Set([
  'node_modules',
  'dist',
  'chat-core',
  '.cache',
  'artifacts',
  'test',
]);

const SOURCE_EXTS = new Set(['.js', '.ts', '.tsx', '.mjs', '.cjs']);

function walk(dir, out = []) {
  let entries;
  try {
    entries = fs.readdirSync(dir, { withFileTypes: true });
  } catch (_) {
    return out;
  }
  for (const entry of entries) {
    if (entry.isDirectory()) {
      if (SKIP_DIR_NAMES.has(entry.name)) continue;
      walk(path.join(dir, entry.name), out);
    } else if (entry.isFile() && SOURCE_EXTS.has(path.extname(entry.name))) {
      out.push(path.join(dir, entry.name));
    }
  }
  return out;
}

function stripCommentsAndStrings(source) {
  let out = '';
  let i = 0;
  const keepNewlines = (chunk) => chunk.replace(/[^\n]/g, ' ');
  while (i < source.length) {
    const c = source[i];
    const next = source[i + 1];
    if (c === '/' && next === '/') {
      const end = source.indexOf('\n', i);
      const stop = end === -1 ? source.length : end;
      out += keepNewlines(source.slice(i, stop));
      i = stop;
    } else if (c === '/' && next === '*') {
      const end = source.indexOf('*/', i + 2);
      const stop = end === -1 ? source.length : end + 2;
      out += keepNewlines(source.slice(i, stop));
      i = stop;
    } else if (c === '"' || c === "'" || c === '`') {
      const quote = c;
      let j = i + 1;
      while (j < source.length) {
        if (source[j] === '\\') {
          j += 2;
          continue;
        }
        if (source[j] === quote) {
          j += 1;
          break;
        }
        j += 1;
      }
      out += keepNewlines(source.slice(i, j));
      i = j;
    } else {
      out += c;
      i += 1;
    }
  }
  return out;
}

const coreFiles = () => walk(coreSrcRoot);

test('public chat-core source stays platform-neutral', () => {
  assert.ok(coreFiles().length > 0, 'public core source is present');
  const bannedImports = ['electron', 'react-native', 'react-dom'];
  const bannedGlobals = ['document', 'window', 'navigator', 'localStorage', 'HTMLElement'];
  const offenders = [];

  for (const file of coreFiles()) {
    const rel = path.relative(repoRoot, file).split(path.sep).join('/');
    const lines = fs.readFileSync(file, 'utf8').split(/\r?\n/);
    for (let i = 0; i < lines.length; i += 1) {
      const code = lines[i].replace(/\/\/.*$/, '');
      for (const name of bannedImports) {
        if (new RegExp(`(?:from\\s+|require\\(\\s*)['"]${name}(?:/[^'"]*)?['"]`).test(code)) {
          offenders.push(`${rel}:${i + 1}: imports ${name}`);
        }
      }
      const stripped = stripCommentsAndStrings(lines[i]);
      for (const name of bannedGlobals) {
        if (new RegExp(`(^|[^\\w$])(?:globalThis\\.)?${name}\\s*[.\\[]`).test(stripped)) {
          offenders.push(`${rel}:${i + 1}: uses ${name}`);
        }
      }
    }
  }

  assert.deepEqual(offenders, []);
});

test('shared chat core declares and packages its production hash imports', () => {
  const corePackage = JSON.parse(fs.readFileSync(path.join(coreRoot, 'package.json'), 'utf8'));
  const lock = JSON.parse(fs.readFileSync(path.join(repoRoot, 'package-lock.json'), 'utf8'));
  assert.equal(corePackage.dependencies?.['@noble/hashes'], '^2.2.0');
  assert.equal(lock.packages?.['pentacle-chat-core']?.dependencies?.['@noble/hashes'], '^2.2.0');
  assert.equal(lock.packages?.['node_modules/@noble/hashes']?.dev, undefined);

  for (const subpath of ['@noble/hashes/sha2.js', '@noble/hashes/utils.js']) {
    const resolved = require.resolve(subpath, { paths: [coreRoot] });
    assert.ok(
      resolved.includes(`${path.sep}node_modules${path.sep}@noble${path.sep}hashes${path.sep}`),
      `${subpath} resolves from the packaged production dependency`,
    );
  }
});
