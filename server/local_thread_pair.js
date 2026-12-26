'use strict';

const crypto = require('node:crypto');
const readline = require('node:readline');
const { localBindingStore, browserKey, digest } = require('./local_thread_binding');

const TTL = 120_000;
const remoteMarkers = ['PENTACLE_STREAM_ID', 'AGENT_ORCH_STREAM_ID', 'AGENT_ORCH_INTERNAL_LEADER_STREAM_ID',
  'TMUX', 'TMUX_PANE', 'STY', 'SSH_TTY', 'SSH_CLIENT', 'SSH_CONNECTION'];

function localTerminal({ stdin, stdout, env }) {
  return stdin?.isTTY === true && stdout?.isTTY === true && !stdin.destroyed
    && !remoteMarkers.some(key => Object.hasOwn(env, key));
}

function directLocalRequest(req) {
  const { localAddress, remoteAddress, localPort } = req.socket;
  if (localAddress !== '127.0.0.1' || remoteAddress !== '127.0.0.1' || !localPort
    || !/^\/cc(?:\?|$)/.test(req.url)) return false;
  const authority = '127.0.0.1:' + localPort;
  const headers = req.headersDistinct;
  return headers.host?.length === 1 && headers.host[0] === authority
    && headers.origin?.length === 1 && headers.origin[0] === 'http://' + authority
    && !Object.keys(headers).some(name => /^(?:forwarded$|via$|x-forwarded|x-real-ip$|tailscale-|x-original-|proxy-)/.test(name));
}

function signed(key, signature, origin, challenge) {
  if (typeof signature !== 'string' || !/^[A-Za-z0-9_-]{86}$/.test(signature)) return false;
  const bytes = Buffer.from(signature, 'base64url');
  const publicKey = browserKey(key);
  if (!publicKey || bytes.toString('base64url') !== signature) return false;
  const data = JSON.stringify(['pentacle-thread-pair-v1', origin, challenge, key]);
  return crypto.verify('sha256', Buffer.from(data), { key: publicKey, dsaEncoding: 'ieee-p1363' }, bytes);
}

function createLocalThreadPairing({ profilePath, appRoot, operator, authorized, terminal = process,
  now = () => performance.now() }) {
  const store = localBindingStore(profilePath, appRoot);
  if (!store) return null;
  const clients = new Map(), requests = new Map(), attempts = [];
  let input;
  const log = outcome => terminal.stdout.write('[web] Threads ' + outcome + '\n');
  const interactive = () => !!input && !input.closed && localTerminal(terminal);
  function invalidate(sender) {
    clients.delete(sender);
    for (const [id, request] of requests) if (request.sender === sender) requests.delete(id);
  }
  function revoke(sender) {
    const client = clients.get(sender);
    invalidate(sender);
    client?.disconnect();
  }
  function state(sender) {
    const client = clients.get(sender);
    if (!client || !authorized(sender)) return null;
    const actor = operator();
    const binding = store.lookup(actor, client.origin);
    if (!binding) return null;
    return { client, actor, ...binding };
  }
  function live(sender) {
    const proof = clients.get(sender)?.proof;
    if (!proof) return null;
    const value = state(sender);
    if (!value || proof.actor !== value.actor || proof.namespace !== value.record?.namespace
      || proof.publicKey !== value.record.publicKey) {
      revoke(sender);
      return null;
    }
    return proof;
  }
  function get(event) {
    const proof = live(event?.sender);
    if (!proof) return null;
    proof.issued = true;
    return { namespace: proof.namespace };
  }
  function isCurrent(sender, namespace) {
    const proof = live(sender);
    return !!proof?.issued && proof.namespace === namespace;
  }
  function challenge({ sender }) {
    const value = state(sender);
    if (!value || (!value.record && !interactive())) return null;
    const challenge = crypto.randomBytes(32).toString('hex');
    const enroll = !value.record;
    value.client.pending = { challenge, expires: now() + TTL, actor: value.actor,
      binding: value.binding, namespace: value.record?.namespace };
    return { challenge, enroll };
  }
  function prove({ sender }, key, signature, enroll) {
    const client = clients.get(sender), pending = client?.pending;
    if (!pending) return null;
    client.pending = null;
    const value = state(sender);
    if (!value || pending.expires <= now() || pending.actor !== value.actor
      || pending.binding !== value.binding || pending.namespace !== value.record?.namespace) return null;
    if (value.record) {
      if (enroll !== false || value.record.publicKey !== key || !signed(key, signature, client.origin, pending.challenge)) return null;
      client.proof = { actor: value.actor, namespace: value.record.namespace, publicKey: key, issued: false };
      return { paired: true };
    }
    if (enroll !== true || !interactive()) return null;
    const time = now();
    while (attempts.length && attempts[0] <= time - 60_000) attempts.shift();
    if (attempts.length >= 5) { log('pairing refused'); return null; }
    attempts.push(time);
    if (!signed(key, signature, client.origin, pending.challenge)) { log('pairing refused'); return null; }
    const id = digest(['pair-v1', pending.binding, client.origin, key, pending.challenge]).slice(0, 32).toUpperCase();
    if (requests.has(id)) return null;
    requests.set(id, { sender, key, ...pending });
    log('pairing requested');
    return { id };
  }
  function confirm(id) {
    const request = requests.get(id);
    requests.delete(id);
    if (!request || request.expires <= now()) return false;
    const value = state(request.sender);
    if (!value || value.actor !== request.actor || value.binding !== request.binding || value.record
      || !store.create(request.binding, request.key)) return false;
    requests.clear();
    return true;
  }
  if (localTerminal(terminal)) {
    input = readline.createInterface({ input: terminal.stdin, terminal: false });
    input.on('line', line => {
      if (!interactive()) return;
      if (line === 'unpair') {
        const removed = store.remove();
        requests.clear();
        for (const [sender, client] of clients) {
          client.pending = null;
          if (client.proof) revoke(sender);
        }
        log(removed ? 'unpaired' : 'unpair refused');
      } else {
        const match = /^pair ([0-9A-F]{32})$/.exec(line);
        log(match && confirm(match[1]) ? 'paired' : 'pairing refused');
      }
    });
  }
  // Also retire idle panels when the daemon disconnects or the binding changes.
  function revalidate() {
    for (const [id, request] of requests) if (request.expires <= now()) requests.delete(id);
    for (const [sender, client] of clients) if (client.proof) live(sender);
  }
  const watch = setInterval(revalidate, 1000);
  watch.unref();
  function attach(sender, req, disconnect) {
    if (directLocalRequest(req)) clients.set(sender, { origin: req.headers.origin, disconnect });
  }
  function close() {
    clearInterval(watch);
    input?.close();
    requests.clear();
    clients.clear();
  }
  return { attach, get, isCurrent, invalidate, revalidate, challenge, prove, close };
}

function registerThreadPairHandlers(collector, pairing) {
  collector.handle('thread-pair:challenge', pairing?.challenge || (() => null));
  collector.handle('thread-pair:prove', pairing?.prove || (() => null));
}

module.exports = { createLocalThreadPairing, registerThreadPairHandlers };
