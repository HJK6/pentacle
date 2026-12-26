'use strict';
const fs = require('node:fs');
const path = require('node:path');
const mobile = require('./design_mobile.json');

// The writer and the author read the same definitions. Never take expectations
// from the submitted HTML, whose styles are exactly what we want to check.
function webThemes(css) {
  css = css.replace(/\/\*[\s\S]*?\*\//g, '');
  function rule(selector) {
    const at = css.indexOf(selector + '{');
    if (at < 0) throw new Error('Missing Web style ' + selector);
    const start = at + selector.length + 1;
    return Object.fromEntries(css.slice(start, css.indexOf('}', start)).split(';').map(pair => pair.trim().split(':')));
  }
  const base = rule(':root,.sw-dark');
  const themes = {};
  for (const theme of ['dark', 'light', 'cosmic']) {
    const tokens = { ...base, ...rule('.sw-' + theme) };
    const resolve = value => value.replace(/var\((--[\w-]+)\)/g, (_, key) => {
      if (!tokens[key]) throw new Error('Missing Web token ' + key);
      return tokens[key];
    });
    const roles = {};
    for (const [role, selector] of Object.entries({ title: '.card-title', body: 'body', button: '.start' })) {
      const { font, color } = rule(selector);
      const match = resolve(resolve(font)).match(/^(?:(\d+) )?([\d.]+)px(?:\/[\d.]+)? ([^,]+)/);
      if (!match) throw new Error('Check Web font for ' + selector);
      roles[role] = { font: match[3], weight: Number(match[1] || 400), size: Number(match[2]), color: resolve(color) };
    }
    themes[theme] = roles;
  }
  return themes;
}

function projectStyles(project, root = path.join(__dirname, 'design_styles')) {
  if (/^pentacle(?:-|$)/.test(project)) {
    const web = webThemes(fs.readFileSync(path.join(__dirname, '../renderer/next/style.css'), 'utf8'));
    const phone = {};
    for (const [theme, palette] of Object.entries(mobile.themes)) {
      phone[theme] = {};
      for (const [role, style] of Object.entries(mobile.roles)) phone[theme][role] = { ...style, color: palette[style.color] };
    }
    return { web, mobile: phone };
  }
  if (!/^[a-z0-9][a-z0-9-]{0,79}$/.test(project)) throw new Error('Invalid design project');
  const file = path.join(root, project + '.json');
  return fs.existsSync(file) ? JSON.parse(fs.readFileSync(file, 'utf8')) : null;
}

function stylesheet(themes) {
  const rules = [];
  for (const [theme, roles] of Object.entries(themes)) {
    for (const [role, { font, weight, size, color }] of Object.entries(roles)) {
      rules.push('html[data-theme="' + theme + '"] [data-design-role="' + role + '"]{font-family:' +
        font + ';font-size:' + size + 'px;font-weight:' + (weight || 400) + ';color:' + color + '}');
    }
  }
  return rules.join('\n');
}

if (require.main === module) {
  const [, , project, surface] = process.argv;
  const themes = projectStyles(project)?.[surface];
  if (!themes) throw new Error('Expected a configured project and surface (web or mobile)');
  console.log(stylesheet(themes));
}

// Serialized into the same isolated Chromium world that measures content edges.
async function checkText(themes, required) {
  const theme = document.documentElement.dataset.theme;
  const roles = Object.hasOwn(themes, theme) && themes[theme];
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  const range = document.createRange();
  let text = false, tagged = false;
  for (let node; (node = walker.nextNode());) {
    if (!node.data.trim()) continue;
    const owner = node.parentElement;
    range.selectNodeContents(node);
    if (!range.getClientRects().length || !owner.checkVisibility({ opacityProperty: true, visibilityProperty: true })) continue;
    text = true;
    const part = owner.closest('[data-design-role]');
    if (!part) continue;
    tagged = true;
    const role = part.dataset.designRole;
    const label = (role || '(empty role)') + ' in ' + (theme || '(missing theme)') + ': ';
    if (!roles) return label + 'set data-theme on html to ' + Object.keys(themes).join(' or ');
    if (!Object.hasOwn(roles, role)) return label + 'use data-design-role ' + Object.keys(roles).join(' or ');
    const expected = roles[role], style = getComputedStyle(owner);
    const family = style.fontFamily.split(',')[0].replace(/["']/g, '').trim();
    const rgb = expected.color.match(/^#([\da-f]{2})([\da-f]{2})([\da-f]{2})$/i);
    if (!rgb) return label + 'expected a six-digit project colour';
    for (const [key, want, got] of [
      ['font', expected.font, family],
      ['size', expected.size + 'px', style.fontSize],
      ['color', 'rgb(' + rgb.slice(1).map(c => parseInt(c, 16)).join(', ') + ')', style.color],
    ]) {
      if (want !== got) return label + key + ' expected ' + want + ', got ' + got;
    }
    if (!['system-ui', 'sans-serif', 'serif', 'monospace'].includes(family)) {
      const faces = await document.fonts.load(style.fontWeight + ' ' + style.fontSize + ' "' + family + '"', node.data).catch(() => []);
      if (!faces.length) return label + 'load the ' + family + ' font in the mock';
    }
  }
  if (text && !tagged) {
    const warning = 'Not checked: this screen has no design parts marked';
    if (required) return warning + '. Please tag visible text with data-design-role="title", "body" or "button"';
    return { warning };
  }
  return null;
}

module.exports = { projectStyles, webThemes, stylesheet, checkText };
