'use strict';

// The daemon sends the complete session list every few seconds and most of it is
// unchanged. A browser that asks for changes gets one complete list per socket,
// then only the changed fields. A socket keeps its order, so nothing can be missed.

const FRAME = 'session.inventory';

function rowsById(sessions) {
  const rows = new Map();
  for (const row of sessions) {
    if (!row || typeof row !== 'object' || typeof row.stream_id !== 'string' || rows.has(row.stream_id)) return null;
    const fields = new Map();
    for (const [name, value] of Object.entries(row)) {
      const text = JSON.stringify(value);
      if (text !== undefined) fields.set(name, text);
    }
    rows.set(row.stream_id, fields);
  }
  return rows;
}

/** Host side: turns each complete list into { version, full, changes }. */
function createSessionListEncoder() {
  let version = 0, held = null;
  return function encode(frame) {
    const { sessions, ...rest } = frame;
    const rows = Array.isArray(sessions) ? rowsById(sessions) : null;
    const base = version, before = held;
    held = rows; version += 1;
    if (!rows) return { version: null, full: frame, base: null, changes: null };
    const full = { ...frame, list_version: version };
    if (!before) return { version, full, base: null, changes: null };
    const changed = [];
    for (const [id, fields] of rows) {
      const old = before.get(id), set = {}, gone = [];
      for (const [name, text] of fields) if (old?.get(name) !== text) set[name] = JSON.parse(text);
      for (const name of old?.keys() || []) if (!fields.has(name)) gone.push(name);
      if (!old || Object.keys(set).length || gone.length) changed.push([id, set, ...(gone.length ? [gone] : [])]);
    }
    const order = [...rows.keys()], previous = [...before.keys()];
    const same = order.length === previous.length && order.every((id, index) => id === previous[index]);
    return { version, full, base, changes: { ...rest, list_version: version, list_base: base, changed, ...(!same && { order }) } };
  };
}

/** Browser side: gives back the complete list, or null when the change does not fit. */
function createSessionListDecoder() {
  let version = null, sessions = [];
  return function decode(frame) {
    if (frame?.type !== FRAME) return frame;
    const { list_version: next = null, list_base: base, changed, order, ...rest } = frame;
    if (base === undefined) {
      version = next; sessions = Array.isArray(frame.sessions) ? frame.sessions : [];
      return next === null ? frame : rest;
    }
    if (version === null || base !== version) { version = null; return null; }
    const rows = new Map(sessions.map(row => [row.stream_id, row]));
    for (const [id, set, gone = []] of changed) {
      const row = { ...rows.get(id), ...set };
      for (const name of gone) delete row[name];
      rows.set(id, row);
    }
    sessions = (order || sessions.map(row => row.stream_id)).map(id => rows.get(id));
    version = next;
    return { ...rest, sessions };
  };
}

module.exports = { createSessionListEncoder, createSessionListDecoder };
