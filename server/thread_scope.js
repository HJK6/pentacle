'use strict';

const fs = require('node:fs');
const path = require('node:path');
const SIDECAR = 'thread-storage-scope.v1.json';

function approvedPrivateProfile({ configuredPath, selectedPath, appRoot } = {}) {
  if (![configuredPath, selectedPath, appRoot].every(value => typeof value === 'string' && path.isAbsolute(value))
    || configuredPath !== selectedPath) return false;
  try {
    const profile = fs.realpathSync(configuredPath), root = fs.realpathSync(appRoot);
    if (profile !== configuredPath || root !== appRoot) return false;
    const release = path.dirname(root), releases = path.dirname(release);
    if (path.basename(root) !== 'app' || !/^(?:[0-9a-f]{40}|[0-9a-f]{64})-web$/.test(path.basename(release))
      || path.basename(releases) !== 'releases' || fs.realpathSync(releases) !== releases) return false;
    const inside = (parent, child) => { const relative = path.relative(parent, child);
      return relative === '' || (!relative.startsWith('..' + path.sep) && relative !== '..' && !path.isAbsolute(relative)); };
    return !inside(root, profile) && !inside(releases, profile);
  } catch (_) { return false; }
}

// Read only: the release owner provisions and rotates the binding. No login or
// path is returned on failure. isPrivateProfile must reject release paths.
function readThreadScope({ profilePath, operatorLogin, allowLogins, isPrivateProfile, uid = process.getuid?.() } = {}) {
  if (typeof profilePath !== 'string' || !path.isAbsolute(profilePath) || typeof operatorLogin !== 'string'
    || !operatorLogin || !Array.isArray(allowLogins) || allowLogins.length !== 1 || allowLogins[0] !== operatorLogin
    || typeof isPrivateProfile !== 'function' || !Number.isInteger(uid)) return null;
  let fd;
  try {
    const profile = fs.realpathSync(profilePath);
    if (isPrivateProfile(profile) !== true) return null;
    const dir = fs.realpathSync(path.dirname(profile)), dirInfo = fs.lstatSync(dir);
    if (!dirInfo.isDirectory() || dirInfo.isSymbolicLink() || dirInfo.uid !== uid || (dirInfo.mode & 0o7777) !== 0o700) return null;
    const file = path.join(dir, SIDECAR), before = fs.lstatSync(file);
    if (!before.isFile() || before.isSymbolicLink() || before.uid !== uid || (before.mode & 0o7777) !== 0o600 || before.size > 512) return null;
    fd = fs.openSync(file, fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW);
    const opened = fs.fstatSync(fd);
    if (!opened.isFile() || opened.uid !== uid || (opened.mode & 0o7777) !== 0o600 || opened.size > 512
      || before.dev !== opened.dev || before.ino !== opened.ino) return null;
    const bytes = Buffer.alloc(513), length = fs.readSync(fd, bytes, 0, bytes.length, 0);
    if (length > 512) return null;
    const content = bytes.subarray(0, length).toString('utf8');
    const after = fs.lstatSync(dir);
    if (!after.isDirectory() || after.isSymbolicLink() || after.uid !== uid || (after.mode & 0o7777) !== 0o700
      || after.dev !== dirInfo.dev || after.ino !== dirInfo.ino) return null;
    const keys = [...content.matchAll(/"(?:\\.|[^"\\])*"(?=\s*:)/g)].map(match => JSON.parse(match[0]));
    if (keys.length !== 3 || new Set(keys).size !== 3 || !['version', 'operator_login', 'namespace'].every(key => keys.includes(key))) return null;
    const value = JSON.parse(content);
    if (!value || Array.isArray(value) || typeof value !== 'object' || Object.keys(value).length !== 3
      || value.version !== 1 || value.operator_login !== operatorLogin || typeof value.namespace !== 'string'
      || !/^[0-9a-f]{64}$/.test(value.namespace)) return null;
    return value.namespace;
  } catch (_) { return null; }
  finally { if (fd !== undefined) { try { fs.closeSync(fd); } catch (_) {} } }
}
function createThreadScopeAuthority({ identityAuth, viewerForSender, isOperator, isAuthorizedSender, readScope } = {}) {
  const issued = new WeakMap();
  function allowed(sender) {
    return identityAuth === true && typeof viewerForSender === 'function'
      && typeof isOperator === 'function' && typeof isAuthorizedSender === 'function'
      && isAuthorizedSender(sender) === true && isOperator(viewerForSender(sender)) === true;
  }
  function get(event) {
    const sender = event?.sender;
    if (!allowed(sender) || typeof readScope !== 'function') return null;
    const namespace = readScope();
    if (!namespace || !allowed(sender)) return null;
    issued.set(sender, namespace);
    return { namespace };
  }
  function isCurrent(sender, namespace) {
    if (!allowed(sender) || typeof readScope !== 'function' || !namespace || issued.get(sender) !== namespace) return false;
    const value = readScope();
    if (!value || value !== namespace || !allowed(sender)) { issued.delete(sender); return false; }
    return true;
  }
  return { get, isCurrent, invalidate(sender) { if (sender) issued.delete(sender); } };
}
function createThreadScopeHandler(options) { return createThreadScopeAuthority(options).get; }
async function runScopedThreadOperation({ authority, sender, namespace, operation } = {}) {
  if (!authority?.isCurrent?.(sender, namespace) || typeof operation !== 'function') throw new Error('Thread scope unavailable');
  let result;
  try { result = await operation(); }
  catch (error) {
    if (!authority.isCurrent(sender, namespace)) throw new Error('Thread scope unavailable');
    throw error;
  }
  if (!authority.isCurrent(sender, namespace)) throw new Error('Thread scope unavailable');
  return result;
}
module.exports = { approvedPrivateProfile, readThreadScope, createThreadScopeAuthority, createThreadScopeHandler, runScopedThreadOperation };
