'use strict';

const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');

const FILE = 'thread-local-browser.v1.json';
const hex = value => typeof value === 'string' && /^[0-9a-f]{64}$/.test(value);
const digest = parts => crypto.createHash('sha256').update(JSON.stringify(parts)).digest('hex');

function browserKey(value) {
  if (typeof value !== 'string' || !/^[A-Za-z0-9_-]{122}$/.test(value)) return null;
  try {
    const format = { type: 'spki', format: 'der' };
    const key = crypto.createPublicKey({ key: Buffer.from(value, 'base64url'), ...format });
    return key.asymmetricKeyType === 'ec' && key.asymmetricKeyDetails?.namedCurve === 'prime256v1'
      && key.export(format).toString('base64url') === value ? key : null;
  } catch { return null; }
}

function profileIdentity(profile, appRoot) {
  try {
    const uid = process.getuid?.();
    if (!Number.isInteger(uid) || !path.isAbsolute(profile) || fs.realpathSync(profile) !== profile) return null;
    const root = fs.realpathSync(appRoot);
    const dir = path.dirname(profile);
    if (dir === root || dir.startsWith(root + path.sep)) return null;
    const folder = fs.lstatSync(dir), file = fs.lstatSync(profile);
    if (!folder.isDirectory() || folder.uid !== uid || (folder.mode & 0o7777) !== 0o700
      || !file.isFile() || file.uid !== uid || file.nlink !== 1 || (file.mode & 0o7022)) return null;
    return digest(['local-profile-v1', uid, profile, folder.dev, folder.ino]);
  } catch { return null; }
}

function validFile(stat) {
  return stat.isFile() && stat.uid === process.getuid() && stat.nlink === 1
    && (stat.mode & 0o7777) === 0o600 && stat.size <= 1024;
}

function encode({ profile, binding, publicKey, namespace }) {
  return JSON.stringify({ version: 1, profile, binding, publicKey, namespace }) + '\n';
}

// Absence permits a new binding. An unreadable, malformed or foreign record
// must never be mistaken for an empty slot.
function read(file, profile) {
  let before;
  try { before = fs.lstatSync(file); }
  catch (error) { if (error.code === 'ENOENT') return null; throw error; }
  if (!validFile(before)) throw new Error('Invalid binding');
  const fd = fs.openSync(file, fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW);
  try {
    const opened = fs.fstatSync(fd);
    if (!validFile(opened) || opened.dev !== before.dev || opened.ino !== before.ino) throw new Error('Invalid binding');
    const bytes = Buffer.alloc(1025), count = fs.readSync(fd, bytes, 0, bytes.length, 0);
    const content = bytes.subarray(0, count).toString('utf8');
    const record = JSON.parse(content);
    if (count !== opened.size || record.profile !== profile || !hex(record.binding) || !hex(record.namespace)
      || !browserKey(record.publicKey) || encode(record) !== content) throw new Error('Invalid binding');
    return record;
  } finally { fs.closeSync(fd); }
}

function localBindingStore(profile, appRoot) {
  const id = profileIdentity(profile, appRoot);
  if (!id) return null;
  const file = path.join(path.dirname(profile), FILE);
  const current = () => profileIdentity(profile, appRoot) === id;
  function lookup(operator, origin) {
    if (!current() || !hex(operator?.identity)) return null;
    try {
      const binding = digest(['local-binding-v1', id, operator.identity, origin]);
      const record = read(file, id);
      if ((record && record.binding !== binding) || !current()) return null;
      return { binding, record };
    } catch { return null; }
  }
  function create(binding, publicKey) {
    if (!current() || !hex(binding) || !browserKey(publicKey)) return false;
    const record = { profile: id, binding, publicKey, namespace: crypto.randomBytes(32).toString('hex') };
    try {
      fs.writeFileSync(file, encode(record), { flag: 'wx', mode: 0o600 });
      return current() && read(file, id)?.namespace === record.namespace;
    } catch { return false; }
  }
  // An operator can explicitly retire a stale credential's binding. Never
  // remove an arbitrary path or a record belonging to a different profile.
  function remove() {
    try {
      if (!current() || !read(file, id) || !current()) return false;
      fs.unlinkSync(file);
      return true;
    } catch { return false; }
  }
  return { lookup, create, remove };
}

module.exports = { localBindingStore, browserKey, digest };
