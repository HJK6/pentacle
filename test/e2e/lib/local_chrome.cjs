'use strict';
const path = require('path');
const shared = require('./chrome_launch.cjs');

// The shared launch policy plus the switches that keep a test Chrome on local pages: no
// background traffic, and every name that is not local fails to resolve. A gate moves here by
// its require line alone. The switches do not stand in chrome_launch.cjs, because
// lib/design_record.cjs keys every design picture on that file's SHA-256: a change there would
// take every picture again.
const RESOLVER = '--host-resolver-rules=';
const LOCAL_ONLY = ['MAP * ^NOTFOUND', 'EXCLUDE 127.0.0.1', 'EXCLUDE localhost'];

// A served host is excluded by its exact name only: no pattern, no port, no list.
function exactHost(host) {
  if (typeof host !== 'string' || !/^[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)*$/.test(host)) {
    throw new Error(`served host must be one exact host name, not ${JSON.stringify(host)}`);
  }
  return host;
}

// Chrome honours only the last --host-resolver-rules flag, so every rule in `extra` is folded
// into one flag: the callers' rules first, the local-only rules last.
function headlessChromeArgs(extra = [], { servedHost, ...options } = {}) {
  const rules = extra.filter((arg) => arg.startsWith(RESOLVER))
    .flatMap((arg) => arg.slice(RESOLVER.length).split(',').map((rule) => rule.trim()).filter(Boolean));
  const served = servedHost === undefined ? [] : [`EXCLUDE ${exactHost(servedHost)}`];
  return [...shared.headlessChromeArgs(extra.filter((arg) => !arg.startsWith(RESOLVER)), options),
    '--disable-background-networking', RESOLVER + [...rules, ...LOCAL_ONLY, ...served].join(', ')];
}

// The environment for a synthetic test Chrome only: its system bus address names a path in
// `dir` that is never made. process.env itself is left as it is.
function localChromeEnv(dir, env = process.env) {
  return { ...env, DBUS_SYSTEM_BUS_ADDRESS: `unix:path=${path.join(dir, 'no-system-bus')}` };
}

module.exports = { headlessChromeArgs, localChromeEnv };
