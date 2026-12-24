'use strict';

function markDesignLinks(transcript, path) {
  for (const link of transcript.querySelectorAll('[data-next-design-link]')) {
    link.setAttribute('aria-pressed', String(path === link.dataset.nextDesignLink));
  }
}

// Catalog board links are pressed while the dashboard card shows their slot, target included.
function markDashboardLinks(transcript, slot) {
  for (const link of transcript.querySelectorAll('[data-next-dashboard-link]:not([data-next-design-link])')) {
    link.setAttribute('aria-pressed', String(slot === link.dataset.nextDashboardLink));
  }
}

const hydrated = new WeakSet();
function hydrateDesignPreviews(transcript, fetchBlob) {
  for (const img of transcript.querySelectorAll('.next-design-preview-image img')) {
    // Thread history keeps unchanged message nodes between refreshes.
    if (hydrated.has(img)) continue;
    hydrated.add(img);
    const well = img.parentElement;
    const show = () => { well.hidden = false; };
    const loadAttachment = async () => {
      if (!img.dataset.png) return;
      try {
        const result = await fetchBlob(img.dataset.png);
        if (!img.isConnected || !result?.ok || !result.content_b64) { hydrated.delete(img); return; }
        img.removeAttribute('src');
        img.addEventListener('load', show, { once: true });
        img.src = 'data:image/png;base64,' + result.content_b64;
      } catch {
        hydrated.delete(img);
        // The button remains a text preview if neither source can be read.
      }
    };
    if (img.dataset.media) {
      img.addEventListener('load', show, { once: true });
      img.addEventListener('error', loadAttachment, { once: true });
      img.src = img.dataset.media;
    } else {
      void loadAttachment();
    }
  }
}

module.exports = { markDesignLinks, markDashboardLinks, hydrateDesignPreviews };
