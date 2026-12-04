'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
test('next stylesheet keeps colour and typeface literals in its theme tokens', () => {
  const css = fs.readFileSync(path.join(__dirname, '../renderer/next/style.css'), 'utf8');
  const marker = '/* Theme tokens end here. */';
  assert.ok(css.includes(marker));
  const rules = css.split(marker)[1].replace(/\/\*[\s\S]*?\*\//g, '');
  for (const [, property, value] of rules.matchAll(/(?:^|[;{])\s*([\w-]+)\s*:\s*([^;{}]*)/g)) {
    assert.doesNotMatch(value, /#[0-9a-f]{3,8}\b|\b(?:rgba?|hsla?)\s*\(|\b(?:black|white|transparent|red|green|blue)\b/i, property);
    if (/^font(?:-family)?$/.test(property)) assert.doesNotMatch(value, /\b(?:Arial|Roboto|Rajdhani|JetBrains|monospace|sans-serif|serif)\b/i, property);
  }
});
test('light theme uses the softened canvas and readable accents', () => {
  const css = fs.readFileSync(path.join(__dirname, '../renderer/next/style.css'), 'utf8');
  const block = css.match(/html\[data-theme=light\],\.sw-light\{([^}]*)\}/)[1];
  for (const [key, expected] of Object.entries({bg:'#dde1dc', surface:'#e9ece8', float:'#eef0ed', text:'#171c19', accent:'#07694a', ink:'#f6f8f5'})) {
    assert.equal(block.match(new RegExp(`--${key}:([^;]+)`))[1], expected, key);
  }
});
