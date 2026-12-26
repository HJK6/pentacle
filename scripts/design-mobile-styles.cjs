'use strict';
// Read the exact app revision without evaluating React Native or touching its worktree.
const { execFileSync } = require('node:child_process');
const [, , repo, ref] = process.argv;
if (!repo || !ref) throw new Error('usage: node scripts/design-mobile-styles.cjs <mobile checkout> <revision>');
const git = (...args) => execFileSync('git', ['-C', repo, ...args], { encoding: 'utf8' }).trim();
const revision = git('rev-parse', '--verify', '--end-of-options', ref + '^{commit}');
const read = file => git('show', revision + ':' + file);
const shared = read('constants/themes/shared.ts');
const sheet = read('src/components/SummonModal.tsx');

function field(source, pattern) {
  const match = source.match(pattern);
  if (!match) throw new Error('Mobile style source changed, check ' + pattern);
  return match[1];
}
const block = (source, key) => field(source, new RegExp('\\b' + key + ':\\s*\\{([^}]+)'));
const value = (source, key) => field(source, new RegExp('\\b' + key + ":\\s*'([^']+)'"));
function text(name) {
  const rule = block(sheet, name);
  const [family, weight] = field(rule, /fontFamily:\s*Fonts\.([\w.]+)/).split('.');
  return { font: value(block(shared, family), weight), size: Number(field(rule, /fontSize:\s*([\d.]+)/)),
    color: field(rule, /color:\s*Tokens\.palette\.(\w+)/) };
}
const scale = field(shared, /const TypeScale = [{]([^}]+)/);
const roles = {
  title: text('title'),
  body: { font: value(block(shared, 'rajdhani'), 'medium'), size: Number(field(scale, /body:\s*([\d.]+)/)), color: 'text' },
  button: text('submitText'),
};
const themes = {};
for (const theme of ['dark', 'light', 'cosmic']) {
  const palette = block(read('constants/themes/' + theme + '.ts'), 'palette');
  themes[theme] = Object.fromEntries(Object.values(roles).map(({ color }) => [color, value(palette, color)]));
}
console.log(JSON.stringify({ revision, roles, themes }, null, 2));
