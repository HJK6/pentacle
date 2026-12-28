'use strict';

const fs = require('node:fs');
const path = require('node:path');
const { execFileSync } = require('node:child_process');

const CHROME_CANDIDATES = [
  process.env.PENTACLE_CHROME,
  process.env.CHROME_BIN,
  '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
  '/Applications/Chromium.app/Contents/MacOS/Chromium',
  'google-chrome',
  'google-chrome-stable',
  'chromium',
  'chromium-browser',
].filter(Boolean);

function resolveChrome({ required = true, absolute = false } = {}) {
  for (const bin of CHROME_CANDIDATES) {
    if (path.isAbsolute(bin)) {
      try { fs.accessSync(bin, fs.constants.X_OK); return bin; } catch { /* next */ }
    } else {
      try {
        const executable = execFileSync('which', [bin], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'] }).trim();
        return absolute ? path.resolve(executable) : bin;
      } catch { /* next */ }
    }
  }
  if (required) throw new Error(`no Chrome/Chromium on PATH (tried ${CHROME_CANDIDATES.join(', ')})`);
}

module.exports = { resolveChrome };
