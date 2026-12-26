'use strict';

// Pictures on a question card (block images, option images, review screens) are read from their
// blobs once per page and shared by every place that draws them, a failed read included. A picture
// that cannot be read leaves its placeholder; it never blocks answering.
function createQuestionPictures({ cc, document: doc, mounts }) {
  const reads = new Map();

  function picture(blob) {
    const sha = blob?.sha;
    if (!/^[a-f0-9]{64}$/.test(sha || '') || !['image/png', 'image/jpeg'].includes(blob?.mime)) {
      return { read: Promise.reject(new Error('Invalid card picture')) };
    }
    if (reads.has(sha)) return reads.get(sha);
    const entry = { url: null };
    entry.read = Promise.resolve().then(() => cc.chatFetchBlob?.(sha)).then(response => {
      if (!response?.ok || typeof response.content_b64 !== 'string' || !response.content_b64) throw new Error('Picture read failed');
      entry.url = `data:${blob.mime};base64,${response.content_b64}`;
      return entry.url;
    });
    reads.set(sha, entry);
    return entry;
  }

  // A blob can appear in several questions and several copies of the same form.
  function captureFocus(opener) {
    const sha = opener?.dataset?.openPicture;
    if (!sha) return null;
    const form = opener.closest('.next-question-form');
    const id = form?.dataset.questionId;
    const mount = id && [...mounts.values()].find(candidate => candidate.formRefs.get(id) === form);
    if (!mount) return null;
    const pageTop = opener.closest('.nq-page')?.scrollTop;
    const selector = opener.classList.contains('nq-big-pic') ? '.nq-big-pic' : '.nq-pic';
    const matches = root => [...root.querySelectorAll(selector)].filter(node => node.dataset.openPicture === sha);
    const index = matches(form).indexOf(opener);
    return () => {
      const current = mount.formRefs.get(id);
      if (!current?.isConnected || mounts.get(mount.container) !== mount) return;
      const target = current.contains(opener) ? opener : matches(current)[index];
      if (!target || (doc.activeElement !== doc.body && doc.activeElement !== target)) return;
      target.focus({ preventScroll: true });
      const page = target.closest('.nq-page');
      if (page && pageTop !== undefined) page.scrollTop = pageTop;
    };
  }

  function view(url, alt, opener) {
    const restore = captureFocus(opener);
    const dialog = doc.createElement('dialog');
    dialog.className = 'slot-chat-image-viewer';
    dialog.setAttribute('aria-label', alt);
    const close = doc.createElement('button');
    close.type = 'button';
    close.className = 'slot-chat-image-viewer-close';
    close.setAttribute('aria-label', 'Close image viewer');
    close.textContent = '×';
    const img = doc.createElement('img');
    img.className = 'slot-chat-image-viewer-img';
    img.src = url;
    img.alt = alt;
    dialog.append(close, img);
    const shut = () => {
      if (!dialog.isConnected) return;
      dialog.close();
      dialog.remove();
      restore?.();
    };
    // Nothing done in here is also an action on the page behind: a popover or an overlay stays as it was.
    dialog.addEventListener('pointerdown', event => event.stopPropagation());
    dialog.addEventListener('click', event => {
      event.stopPropagation();
      if (event.target !== img) shut();
    });
    // A press on the picture would move the focus to the page, and the next Escape would act there too.
    dialog.addEventListener('mousedown', event => { if (event.target === img) event.preventDefault(); });
    dialog.addEventListener('keydown', event => {
      // A key still held from opening repeats into the close button: it must not press it.
      if (event.repeat && (event.key === 'Enter' || event.key === ' ')) event.preventDefault();
      if (event.key !== 'Escape') return;
      event.preventDefault();
      event.stopPropagation();
      shut();
    });
    dialog.addEventListener('cancel', shut);
    doc.body.appendChild(dialog);
    // A programmatic click can leave a draft field as the browser's modal return target.
    opener.focus({ preventScroll: true });
    dialog.showModal();
  }

  function openable(holder, url, alt, sha) {
    holder.dataset.openPicture = sha;
    holder.setAttribute('role', 'button');
    holder.tabIndex = 0;
    holder.addEventListener('click', () => view(url, alt, holder));
    holder.addEventListener('keydown', event => {
      if (event.key !== 'Enter' && event.key !== ' ') return;
      event.preventDefault();
      if (!event.repeat) view(url, alt, holder);
    });
  }

  // A frame that shows the alt text until the picture arrives, and again if it fails. A `large` one
  // opens once its picture is there.
  function frame(blob, alt, className, { large = false } = {}) {
    const holder = doc.createElement('span');
    holder.className = `next-question-picture ${className || ''}`.trim();
    holder.setAttribute('role', 'img');
    holder.setAttribute('aria-label', alt);
    const placeholder = doc.createElement('span');
    placeholder.className = 'next-question-picture-placeholder';
    placeholder.textContent = alt;
    holder.appendChild(placeholder);
    const show = url => {
      const img = doc.createElement('img');
      img.alt = '';
      img.src = url;
      holder.dataset.loaded = 'true';
      holder.replaceChildren(img);
      if (large) openable(holder, url, alt, blob.sha);
    };
    // A picture that has already opened can be drawn and focused in the same
    // render, even when another refresh follows before the next microtask.
    const entry = picture(blob);
    if (entry.url) show(entry.url);
    else entry.read.then(show).catch(() => { holder.dataset.failed = 'true'; });
    return holder;
  }

  return { source: blob => picture(blob).read, frame, captureFocus };
}

module.exports = { createQuestionPictures };
