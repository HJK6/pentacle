'use strict';

const ATTACHMENT_LIMIT = 5;
const ATTACHMENT_MAX_BYTES = 25 * 1024 * 1024;
const ATTACHMENT_MIMES = new Set(['image/jpeg', 'image/png']);
const READ_LIMIT_MS = 60000;

function randomId(env, prefix) {
  const uuid = env.crypto?.randomUUID?.();
  return uuid ? `${prefix}-${uuid}` : `${prefix}-${Date.now()}-${Math.random().toString(36).slice(2, 9)}`;
}

function readFileAsDataBase64(file, env) {
  const Reader = env.FileReader || globalThis.FileReader;
  if (!Reader) return Promise.reject(new Error('Image reading is unavailable in this browser.'));
  return new Promise((resolve, reject) => {
    const reader = new Reader();
    reader.onload = () => {
      const value = String(reader.result || '');
      resolve(value.includes(',') ? value.slice(value.indexOf(',') + 1) : value);
    };
    reader.onerror = () => reject(reader.error || new Error('Failed to read image.'));
    reader.readAsDataURL(file);
  });
}

function readImageDimensions(previewUrl, env) {
  const ImageClass = env.Image || globalThis.Image;
  if (!ImageClass) return Promise.resolve({});
  return new Promise(resolve => {
    const image = new ImageClass();
    image.onload = () => resolve({ width: image.naturalWidth || undefined, height: image.naturalHeight || undefined });
    image.onerror = () => resolve({});
    image.src = previewUrl;
  });
}

function decodedBase64Length(value) {
  const padding = (String(value).match(/=+$/) || [''])[0].length;
  return Math.floor(String(value).length * 3 / 4) - padding;
}

// The pictures of one draft. A picture belongs to it from the pick on, whichever
// box shows the draft, and never counts as an edit of its words.
function createDraftPictures(env) {
  const views = new Set(), urls = () => env.URL || globalThis.URL;
  const limit = Math.min(ATTACHMENT_LIMIT, Math.max(1, Math.floor(Number(env.PentacleChatCore?.MAX_CHAT_ATTACHMENTS) || ATTACHMENT_LIMIT)));
  let items = [], notice = '';
  // Without an open box the message waits for the next one.
  function changed(message = '') {
    if (message) notice = message;
    for (const view of [...views]) view(notice);
    if (views.size) notice = '';
  }
  // A sent message still shows the local preview, so its address is kept.
  function drop(gone, keepPreview = false) {
    const leaving = items.filter(item => gone.includes(item));
    items = items.filter(item => !gone.includes(item));
    if (!keepPreview) for (const item of leaving) if (item.previewUrl) urls()?.revokeObjectURL?.(item.previewUrl);
    changed();
  }
  async function read(item, file) {
    let timer;
    try {
      const [dataBase64, { width, height }] = await Promise.race([
        Promise.all([readFileAsDataBase64(file, env), readImageDimensions(item.previewUrl, env)]),
        new Promise((_, reject) => { timer = globalThis.setTimeout(() => reject(new Error('This image could not be read.')), READ_LIMIT_MS); }),
      ]);
      if (!width || !height || decodedBase64Length(dataBase64) !== item.bytes) throw new Error('This JPEG or PNG image could not be decoded.');
      Object.assign(item, { dataBase64, width, height, reading: false });
      if (items.includes(item)) changed();
    } catch (reason) {
      if (!items.includes(item)) return;
      drop([item]);
      changed(reason instanceof Error ? reason.message : 'This image could not be read.');
    } finally { globalThis.clearTimeout(timer); }
  }
  return {
    get items() { return items; },
    reading: () => items.some(item => item.reading),
    watch(view) {
      views.add(view);
      return () => views.delete(view);
    },
    takeNotice() { const message = notice; notice = ''; return message; },
    drop,
    say: changed,
    // A message names the pictures it takes before it is stored. Once it is found
    // in the store they have left the draft, whichever box looks.
    carry(taken, message) {
      if (taken.some(item => !items.includes(item))) return false;
      for (const item of taken) item.messages = [...(item.messages || []), message];
      return true;
    },
    carried: () => items.some(item => item.messages),
    left(messages) {
      const gone = items.filter(item => item.messages?.some(id => messages.includes(id)));
      if (gone.length) drop(gone);
    },
    async pick(files) {
      const selected = Array.from(files || []), added = [];
      const accepted = selected.filter(file => file && ATTACHMENT_MIMES.has(String(file.type || '').toLowerCase()));
      let problem = accepted.length === selected.length ? '' : 'Only JPEG and PNG image attachments are supported.';
      for (const file of accepted) {
        if (items.length >= limit) { problem = `At most ${limit} images can be attached.`; break; }
        const bytes = Number(file.size);
        if (!bytes || !Number.isSafeInteger(bytes) || bytes > ATTACHMENT_MAX_BYTES) {
          problem = bytes ? 'Each image must be 25 MiB or smaller.' : 'Empty images cannot be attached.';
          continue;
        }
        const previewUrl = urls()?.createObjectURL?.(file);
        if (!previewUrl) { problem = 'Image preview is unavailable in this browser.'; continue; }
        const item = { id: randomId(env, 'att'), name: file.name || 'image', mime: file.type, bytes, previewUrl, reading: true };
        items.push(item); added.push([item, file]);
      }
      changed(problem);
      await Promise.all(added.map(([item, file]) => items.includes(item) && read(item, file)));
    },
    // The uploaded pictures that are stored with the draft, each one for itself, also when two are equal.
    // One that is already here stays the same picture.
    restore(images = []) {
      const known = items.filter(item => item.saved);
      items = [...images.map((saved, index) => {
        const at = known.findIndex(item => item.saved.key === saved.key);
        return at < 0 ? { saved, id: randomId(env, 'saved'), name: 'Image ' + (index + 1) } : known.splice(at, 1)[0];
      }), ...items.filter(item => !item.saved)];
      changed();
    },
  };
}

// The pictures of a saved thread or first message, for the life of the page.
// Their words have their own store.
const pages = new WeakMap();
function pagePictures(env, namespace, place) {
  if (!pages.has(env)) pages.set(env, new Map());
  const kept = pages.get(env), key = JSON.stringify([namespace, place]);
  if (!kept.has(key)) kept.set(key, createDraftPictures(env));
  return kept.get(key);
}

function discardPagePictures(env, namespace) {
  const kept = pages.get(env);
  if (!kept) return;
  for (const [key, pictures] of kept) {
    if (JSON.parse(key)[0] !== namespace) continue;
    kept.delete(key);
    pictures.drop(pictures.items);
  }
}

function draftRecord(drafts, key, env) {
  const previous = drafts.get(key);
  const record = previous && typeof previous === 'object'
    ? previous
    : { text: typeof previous === 'string' ? previous : '', version: 0 };
  if (typeof record.text !== 'string') record.text = '';
  if (!Number.isSafeInteger(record.version)) record.version = 0;
  record.pictures ??= createDraftPictures(env);
  drafts.set(key, record);
  return record;
}

// The drafts of the agent chats, by the account that wrote them. Only a name from the host
// changes the account. What was written before the first one goes to it as it is.
function createAccountDrafts() {
  const accounts = new Map(), boxes = new Set();
  let account = '', drafts = new Map();
  let suspended = null;
  return {
    get: key => drafts.get(key),
    set: (key, record) => drafts.set(key, record),
    watch(box) { boxes.add(box); return () => boxes.delete(box); },
    // Native thread composers share their stream's Chat box. Remove only
    // thread edits until the same account has been verified again.
    suspendThreads(namespace, revoked, owns) {
      const held = new Map();
      for (const [key, record] of drafts) {
        if (!owns(key, record)) continue;
        drafts.delete(key);
        if (revoked) record.pictures?.drop(record.pictures.items);
        else held.set(key, record);
      }
      suspended = held.size ? { namespace, held } : null;
      for (const box of [...boxes]) box();
    },
    // True when another account takes over.
    name(next) {
      if (!next || (next === account && next !== suspended?.namespace)) return false;
      const taken = !!account && next !== account;
      if (taken) drafts = accounts.get(next) || new Map();
      if (next === suspended?.namespace) {
        for (const [key, record] of suspended.held) {
          const current = drafts.get(key);
          if (!current?.text && !current?.pictures?.items.length) drafts.set(key, record);
        }
        suspended = null;
      }
      accounts.set(next, drafts); account = next;
      for (const box of [...boxes]) box();
      return taken;
    },
  };
}

module.exports = { createDraftPictures, pagePictures, discardPagePictures, draftRecord, createAccountDrafts };
