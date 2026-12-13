'use strict';

// Pictures on a question card (block images, option images, review screens) are read from their
// blobs once per page and shared by every place that draws them. A picture that cannot be read
// leaves its placeholder; it never blocks answering.
function createQuestionPictures({ cc, document: doc }) {
  const reads = new Map();

  function source(blob) {
    const sha = blob?.sha;
    if (!/^[a-f0-9]{64}$/.test(sha || '') || !['image/png', 'image/jpeg'].includes(blob?.mime)) {
      return Promise.reject(new Error('Invalid card picture'));
    }
    if (reads.has(sha)) return reads.get(sha);
    const read = Promise.resolve().then(() => cc.chatFetchBlob?.(sha)).then(response => {
      if (!response?.ok || typeof response.content_b64 !== 'string' || !response.content_b64) throw new Error('Picture read failed');
      return `data:${blob.mime};base64,${response.content_b64}`;
    }).catch(error => {
      reads.delete(sha);
      throw error;
    });
    reads.set(sha, read);
    return read;
  }

  // A frame that shows the alt text until the picture arrives, and again if it fails.
  function frame(blob, alt, className) {
    const holder = doc.createElement('span');
    holder.className = `next-question-picture ${className || ''}`.trim();
    holder.setAttribute('role', 'img');
    holder.setAttribute('aria-label', alt);
    const placeholder = doc.createElement('span');
    placeholder.className = 'next-question-picture-placeholder';
    placeholder.textContent = alt;
    holder.appendChild(placeholder);
    source(blob).then(url => {
      const img = doc.createElement('img');
      img.alt = '';
      img.src = url;
      holder.dataset.loaded = 'true';
      holder.replaceChildren(img);
    }).catch(() => { holder.dataset.failed = 'true'; });
    return holder;
  }

  return { source, frame };
}

module.exports = { createQuestionPictures };
