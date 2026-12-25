'use strict';

const { icon, make } = require('./question_blocks');
const { relativeTime } = require('./design_viewer');
const { drawBlock } = require('./report_blocks');

const anchorId = ({ section_id, block_id, part }) => JSON.stringify([section_id, block_id ?? null, part ?? null]);

// One viewer per publication. A review update replaces the marks and threads in place,
// keeping the open section, table order and active text or recording.
function createReportReview({ doc, host, asset, author, authorName, composer, write }) {
  const report = asset.body;
  const root = make(doc, 'div', 'rv-review');
  host.replaceChildren(root);
  host.scrollTop = 0;
  const tables = new Map();
  const anchors = new Map();
  const rows = new Map();
  let review, readOnly, openId = null, box = null;

  function button(parent, cls, label, action, glyph) {
    const el = make(doc, 'button', cls, parent);
    el.type = 'button';
    if (glyph) {
      el.setAttribute('aria-label', label);
      el.append(icon(doc, glyph, 16));
    } else el.textContent = label;
    el.onclick = action;
    return el;
  }

  function closeBox() {
    if (!box) return;
    const old = box;
    box = null;
    old.target.classList.remove('is-picked');
    old.wrap.remove();
    old.voice.close();
  }

  function outside(event) {
    if (box && !box.wrap.contains(event.target) && !box.field.value && !box.field.hidden && !box.sending) closeBox();
  }
  function escape(event) {
    if (event.key === 'Escape' && box && !box.field.value) {
      event.stopPropagation();
      closeBox();
    }
  }
  doc.addEventListener('click', outside, true);
  root.addEventListener('keydown', escape);

  function compose(anchor, parentId) {
    if (readOnly) return;
    // A press elsewhere must not discard or retarget a draft.
    if (box && (box.field.value || box.sending)) {
      box.field.focus({ preventScroll: true });
      box.wrap.scrollIntoView?.({ block: 'nearest' });
      return;
    }
    closeBox();
    const { target, notes, address } = anchor;
    const wrap = make(doc, 'div', 'rv-compose', notes);
    const form = make(doc, 'div', 'rv-box', wrap);
    const field = make(doc, 'textarea', '', form);
    field.rows = 1;
    field.placeholder = 'Comment';
    field.setAttribute('aria-label', 'Comment');
    const submit = button(form, 'rv-send', 'Add', send, 'up');
    const current = box = { wrap, field, target, parentId, address, id: anchorId(address) };
    async function add(body) {
      if (current !== box || !body || current.sending || readOnly) return;
      current.sending = true;
      field.readOnly = true;
      submit.disabled = true;
      const args = parentId ? { parent_comment_id: parentId } : address;
      const saved = await write('assetCommentAdd', { ...args, body });
      if (current !== box) return;
      if (saved) closeBox();
      else {
        current.sending = false;
        field.readOnly = false;
        submit.disabled = false;
      }
    }
    function send() {
      if (!current.voice.submit()) void add(field.value.trim());
    }
    current.voice = composer(form, { box: current, field, submit, send: add });
    field.onkeydown = event => {
      if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
        event.preventDefault();
        send();
      }
    };
    field.oninput = () => {
      field.style.height = 'auto';
      field.style.height = field.scrollHeight + 'px';
    };
    target.classList.add('is-picked');
    field.focus({ preventScroll: true });
    wrap.scrollIntoView?.({ block: 'nearest' });
  }

  function anchor(target, address, notes) {
    if (!notes) {
      notes = make(doc, 'div', 'rv-notes');
      target.after(notes);
    }
    const spot = { target, address, notes };
    anchors.set(anchorId(address), spot);
    if (address.part != null) target.dataset.part = address.part;
    if (address.block_id || address.section_id === 'intro') {
      target.classList.add('rv-point');
      target.onclick = event => {
        if (event.target.closest('button,a,.rv-notes') || event.target.closest('.rv-point') !== target) return;
        if (doc.defaultView.getSelection()?.toString()) return;
        compose(spot);
      };
    }
    return spot;
  }

  function thread(spot, note) {
    const waiting = note.waits_on === 'operator';
    const card = make(doc, 'div', 'rv-note' + (waiting ? ' wait' : ''), spot.notes);
    function entry(item, reply) {
      const line = make(doc, 'p', '', card);
      if (reply) {
        const mine = item.author === 'operator';
        line.className = mine ? 'rv-response' : 'rv-answer';
        const name = make(doc, 'b', '', line, mine ? 'You' : authorName(item.author));
        if (!mine) name.dataset.author = item.author;
      }
      line.append(item.text);
      if (item.sent_revision == null && !readOnly) {
        button(line, 'rv-delete', 'Delete', () => write('assetCommentDelete', { comment_id: item.comment_id }), 'close');
      }
    }
    entry(note, false);
    note.replies.forEach(r => entry(r, true));
    if (waiting && !readOnly) {
      const actions = make(doc, 'div', 'rv-actions', card);
      button(actions, 'rv-resolve', 'Resolve', () => write('assetCommentResolve', { comment_id: note.comment_id, resolved: true }));
      button(actions, 'rv-reply', 'Reply', () => compose(spot, note.comment_id));
    }
  }

  function blocks(parent, section_id, list) {
    for (const block of list) {
      const el = make(doc, 'div', 'rv-block rv-' + block.type, parent);
      el.dataset.blockId = block.id;
      const address = { section_id, block_id: block.id };
      anchor(el, address);
      drawBlock(doc, el, block, {
        tables, redraw: draw,
        part: (target, part, notes) => anchor(target, { ...address, part }, notes),
      });
    }
  }

  function toggle(id) {
    openId = id;
    draw();
  }

  function row(section) {
    const { id } = section;
    const el = make(doc, 'section', 'rv-row', root);
    rows.set(id, el);
    el.dataset.sectionId = id;
    const head = make(doc, 'div', 'rv-head', el);
    const toggleButton = button(head, 'rv-toggle', '', () => toggle(openId === id ? null : id));
    toggleButton.setAttribute('aria-expanded', String(openId === id));
    make(doc, 'b', '', toggleButton, section.title);
    if (section.tag) make(doc, 'span', 'rv-tag ' + (section.tone || 'plain'), toggleButton, section.tag);
    if (section.detail) make(doc, 'span', 'rv-detail', toggleButton, section.detail);
    if (section.summary) make(doc, 'small', '', toggleButton, section.summary);
    button(head, 'rv-comment', 'Comment', () => {
      if (openId !== id) toggle(id);
      compose(anchors.get(anchorId({ section_id: id })));
    }, 'bubble');
    button(head, 'rv-check', 'Accept', event => {
      const accepted = event.currentTarget.getAttribute('aria-pressed') !== 'true';
      void write('assetSectionAccept', { section_id: id, accepted });
    }, 'ok');
    if (openId === id) {
      const body = make(doc, 'div', 'rv-body', el);
      anchor(head, { section_id: id }, make(doc, 'div', 'rv-notes', body));
      blocks(body, id, section.blocks);
    }
  }

  function progress(bar, waiting) {
    bar.replaceChildren();
    const segments = make(doc, 'span', 'rv-segments', bar);
    for (const asked of review.asked) make(doc, 'i', asked.state, segments);
    make(doc, 'b', '', bar, `${review.asked.length - review.left} of ${review.asked.length}`);
    if (!review.left || readOnly) return;
    const remaining = review.asked.filter(a => a.state === 'open');
    if (waiting) {
      button(bar, 'rv-rest', 'Next', () => {
        const order = ['intro', ...rows.keys()];
        const open = new Set(remaining.map(a => a.section_id));
        toggle(order.slice(order.indexOf(openId) + 1).find(id => open.has(id)) || remaining[0].section_id);
        const target = rows.get(openId) || root.querySelector('.rv-note.wait');
        target?.scrollIntoView?.({ block: 'start' });
      });
    } else {
      button(bar, 'rv-rest', 'Accept the rest', () => {
        const accepts = remaining.filter(a => a.section_id !== 'intro').map(a => ({ section_id: a.section_id, accepted: true }));
        if (accepts.length) void write('assetSectionAccept', accepts);
      });
    }
  }

  function paint() {
    // The first 20 depend on the current sort. Incoming replies can also
    // uncover a row while the table is already open.
    let expanded = false;
    function reveal(address) {
      const { section_id, block_id, part } = address;
      const table = tables.get(block_id);
      if (!table || table.all || part == null) return;
      if (anchors.has(anchorId({ section_id, block_id })) && !anchors.has(anchorId(address))) {
        table.all = true;
        expanded = true;
      }
    }
    review.comments.forEach(reveal);
    if (box) reveal(box.address);
    if (expanded) return draw();
    const asked = new Map(review.asked.map(a => [a.section_id, a.state]));
    const accepted = new Map(review.accepts.map(a => [a.section_id, a]));
    const bySection = new Map();
    for (const note of review.comments) {
      if (!bySection.has(note.section_id)) bySection.set(note.section_id, []);
      bySection.get(note.section_id).push(note);
    }
    if (review.asked.length) progress(root.querySelector('.rv-progress'), review.comments.some(c => c.waits_on === 'operator'));
    for (const [id, el] of rows) {
      const head = el.querySelector('.rv-head');
      head.querySelector('.rv-dot')?.remove();
      if (asked.get(id) === 'open') make(doc, 'i', 'rv-dot', head);
      const check = head.querySelector('.rv-check');
      check.setAttribute('aria-pressed', String(accepted.has(id)));
      check.disabled = readOnly || !!accepted.get(id)?.sent;
      const notes = bySection.get(id) || [];
      const unsent = notes.flatMap(c => [c, ...c.replies]).filter(e => e.sent_revision == null).length;
      const comment = head.querySelector('.rv-comment');
      comment.disabled = readOnly;
      comment.classList.toggle('wait', notes.some(c => c.waits_on === 'operator'));
      comment.classList.toggle('sent', !!notes.length && !unsent);
      comment.classList.toggle('pending', !!unsent);
      comment.replaceChildren(icon(doc, 'bubble', 17), String(unsent || notes.length || ''));
    }
    const active = doc.activeElement;
    for (const { notes } of anchors.values()) notes.replaceChildren();
    for (const note of review.comments) {
      const spot = anchors.get(anchorId(note));
      if (spot) thread(spot, note);
    }
    if (box) {
      const spot = anchors.get(box.id);
      // Keep the same field beneath its own header while its row is folded.
      const row = rows.get(box.address.section_id);
      if ((!spot && !row) || readOnly || (box.parentId && !review.comments.some(n => n.comment_id === box.parentId))) closeBox();
      else {
        (spot?.notes || row).append(box.wrap);
        box.target = spot?.target || row.querySelector('.rv-head');
        box.target.classList.add('is-picked');
        if (active === box.field) active.focus({ preventScroll: true });
      }
    }
  }

  function draw() {
    root.replaceChildren();
    anchors.clear();
    rows.clear();
    const title = make(doc, 'div', 'rv-title', root);
    make(doc, 'h2', '', title, report.title);
    const age = asset.updated_at && relativeTime(asset.updated_at, Date.now());
    const meta = make(doc, 'div', 'rv-meta', title);
    make(doc, 'span', '', meta, authorName(author)).dataset.author = author;
    meta.append('  ·  Revision ' + asset.revision + (age ? '  ·  ' + age : ''));
    anchor(title, { section_id: 'intro' });
    blocks(root, 'intro', report.intro || []);
    if (review.asked.length) make(doc, 'div', 'rv-progress', root);
    let group;
    for (const section of report.sections) {
      if (section.group && group !== section.group) make(doc, 'h3', 'rv-group', root, section.group);
      group = section.group;
      row(section);
    }
    paint();
  }

  return {
    revision: asset.revision,
    refreshNames() {
      for (const el of root.querySelectorAll('[data-author]')) {
        const name = authorName(el.dataset.author);
        if (el.textContent !== name) el.textContent = name;
      }
    },
    update(next, locked) {
      review = next;
      readOnly = locked;
      root.classList.toggle('is-locked', locked);
      if (root.firstChild && Boolean(root.querySelector('.rv-progress')) === Boolean(review.asked.length)) paint();
      else draw();
    },
    dispose() {
      doc.removeEventListener('click', outside, true);
      closeBox();
    },
  };
}

module.exports = { createReportReview };
