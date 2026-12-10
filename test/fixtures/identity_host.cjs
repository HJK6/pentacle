'use strict';
// A loopback web host behind synthetic Tailscale identity headers, for access tests.
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const http = require('node:http');

const operator = 'operator@example.test', general = 'general@example.test';
const origin = 'https://fixture.example.test';
const tailnetArgs = (login, binding = false) => ['--auth', 'tailscale', '--origin', origin, '--allow-login', login,
  ...(binding ? ['--operator-login', login] : [])];
const proxy = (login = operator) => ({ 'tailscale-user-login': login, 'x-forwarded-proto': 'https',
  'x-forwarded-for': '100.64.8.4', origin });

function temp(t) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'pentacle-identity-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  return root;
}

// `profile` is the exported object; it is written as a profile file under `root`.
function writeProfile(root, profile) {
  const file = path.join(root, 'profile.js');
  fs.writeFileSync(file, 'module.exports=' + JSON.stringify({ features: { mic: false },
    chatStream: { localHost: 'fixture', hosts: ['local'] }, ...profile }) + ';\n');
  return file;
}

function request(port, url, { headers = {}, method = 'GET', body } = {}) {
  return new Promise((resolve, reject) => {
    const req = http.request({ hostname: '127.0.0.1', port, path: url, headers, method }, res => {
      const chunks = [];
      res.on('data', x => chunks.push(x));
      res.on('end', () => resolve({ status: res.statusCode, headers: res.headers, body: Buffer.concat(chunks) }));
      res.on('error', reject);
    });
    req.setTimeout(5000, () => req.destroy(new Error('Fixture HTTP timeout')));
    req.on('error', reject);
    req.end(body);
  });
}

async function withProfileHost(profile, flags, fn) {
  const { main } = require('../../server/index.js');
  const listeners = Object.fromEntries(['SIGINT', 'SIGTERM'].map(signal => [signal, process.listeners(signal)]));
  let host;
  try {
    try { host = await main(['--port', '0', '--profile', profile, ...flags]); }
    finally {
      for (const [signal, previous] of Object.entries(listeners)) {
        for (const listener of process.listeners(signal)) if (!previous.includes(listener)) process.removeListener(signal, listener);
      }
    }
    return await fn(host);
  } finally {
    if (host) await host.close();
  }
}

module.exports = { operator, general, origin, tailnetArgs, proxy, temp, writeProfile, request, withProfileHost };
