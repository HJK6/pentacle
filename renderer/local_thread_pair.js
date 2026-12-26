'use strict';

const { openThreadIndexedStore } = require('./next/thread_indexed_store');

const algorithm = { name: 'ECDSA', namedCurve: 'P-256' };
const domain = 'pentacle-thread-pair-v1';

function base64url(bytes) {
  return btoa(String.fromCharCode(...new Uint8Array(bytes))).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}

function localOrigin(env, socket) {
  if (env?.isSecureContext !== true || !env.crypto?.subtle || !env.indexedDB) return null;
  const { origin } = env.location;
  const url = new URL(origin);
  if (origin !== url.origin || url.protocol !== 'http:' || url.hostname !== '127.0.0.1' || !url.port) return null;
  if (socket && socket.url !== 'ws://' + url.host + '/cc?lists=changes' && socket.url !== 'ws://' + url.host + '/cc') return null;
  return origin;
}

async function browserKey(env, origin, enroll) {
  const store = await openThreadIndexedStore({ indexedDB: env.indexedDB, name: domain });
  try {
    const read = () => store.transact(tx => tx.get(origin));
    let pair = await read();
    if (pair === undefined && enroll) {
      // Key generation cannot keep an IDB transaction alive. Recheck under
      // the write lock so two tabs enrolling together use the same key.
      const created = await env.crypto.subtle.generateKey(algorithm, false, ['sign', 'verify']);
      await store.transact(async tx => {
        if (await tx.get(origin) === undefined) await tx.put(origin, created);
      });
      pair = await read();
    }
    const key = pair?.privateKey;
    if (key?.type !== 'private' || key.extractable !== false || key.algorithm.name !== algorithm.name
      || key.algorithm.namedCurve !== algorithm.namedCurve || !key.usages.includes('sign')
      || pair.publicKey?.type !== 'public' || pair.publicKey.algorithm.name !== algorithm.name
      || pair.publicKey.algorithm.namedCurve !== algorithm.namedCurve) return null;
    return pair;
  } finally { store.close(); }
}

function createLocalThreadPair(transport, env) {
  let pending;
  async function prove(attempt) {
    const { origin, epoch, openings } = attempt;
    const current = () => {
      const state = transport.connectionState;
      return state.open && state.epoch === epoch && localOrigin(env, transport.socket) === origin;
    };
    const reply = await transport.call('thread-pair:challenge');
    if (!current() || !reply || typeof reply !== 'object' || Array.isArray(reply) || Object.keys(reply).length !== 2
      || typeof reply.challenge !== 'string' || !/^[0-9a-f]{64}$/.test(reply.challenge)
      || typeof reply.enroll !== 'boolean') return null;
    const { challenge, enroll } = reply;
    const authorized = () => current() && (!enroll || openings.some(opening => opening.current()));
    if (!authorized()) return null;
    const pair = await browserKey(env, origin, enroll);
    if (!pair || !authorized()) return null;
    const publicKey = base64url(await env.crypto.subtle.exportKey('spki', pair.publicKey));
    if (!authorized()) return null;
    const bytes = new TextEncoder().encode(JSON.stringify([domain, origin, challenge, publicKey]));
    const signature = await env.crypto.subtle.sign({ name: 'ECDSA', hash: 'SHA-256' }, pair.privateKey, bytes);
    if (signature.byteLength !== 64 || !authorized()) return null;
    const result = await transport.call('thread-pair:prove', publicKey, base64url(signature), enroll);
    if (!current() || !result || typeof result !== 'object' || Array.isArray(result) || Object.keys(result).length !== 1) return null;
    if (result.paired === true) return result;
    return enroll && typeof result.id === 'string' && /^[A-F0-9]{32}$/.test(result.id) ? result : null;
  }

  // One outstanding nonce per socket. A passive caller can join a proof,
  // but only an opening that is still on screen can request enrollment.
  return async function pair(epoch, opening) {
    const origin = localOrigin(env, transport.socket);
    if (!origin) return null;
    if (!pending || pending.epoch !== epoch || pending.origin !== origin) {
      const attempt = { origin, epoch, openings: [] };
      pending = attempt;
      attempt.result = prove(attempt).finally(() => { if (pending === attempt) pending = null; });
    }
    if (opening) pending.openings.push(opening);
    const result = await pending.result;
    const state = transport.connectionState;
    if (!state.open || state.epoch !== epoch || localOrigin(env, transport.socket) !== origin) return false;
    if (result?.id && opening?.current()) opening.onPair(result.id);
    return result?.paired === true;
  };
}

module.exports = { createLocalThreadPair };
