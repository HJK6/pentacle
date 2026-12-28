'use strict';

// Export only the text roles used by the standalone Design writer.
const assert = require('node:assert/strict');
const { execFileSync } = require('node:child_process');
const { webThemes } = require('../lib/design_styles.cjs');
const [, , repo, revision, mode] = process.argv;
if (!repo || !/^[a-f0-9]{40}$/.test(revision) || (mode && mode !== '--check')) {
  throw new Error('usage: node scripts/design-web-styles.cjs <web checkout> <full commit> [--check]');
}
const source = execFileSync('git', ['-C', repo, 'show', revision + ':renderer/next/style.css'], { encoding: 'utf8' });
const roles = webThemes(source);
if (mode) assert.deepEqual(roles, require('../lib/design_web.json'), 'refresh Web text roles from the pinned client');
else process.stdout.write(JSON.stringify(roles, null, 2) + '\n');
