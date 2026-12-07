'use strict';

const model = require('./composer_model');
const { createAudio } = require('./composer_audio');

const { INSTRUMENTS, DRUMS, STEP, pitchName, isBlack, snap, clamp } = model;
const PREFIX = 'pentacle.composer.project.', MELODY_PREFIX = 'pentacle.melody.composition.';
// Computer keys in piano order, as semitones above the lowest shown C.
const KEYS = 'awsedftgyhujkolp;';
const LENGTHS = [[0.25, '¼'], [0.5, '½'], [1, '1'], [2, '2'], [4, '4']];
const esc = text => String(text).replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
const beats = value => `${Number(value.toFixed(2))} ${value === 1 ? 'beat' : 'beats'}`;
const validMelody = score => score && typeof score.id === 'string' && typeof score.name === 'string' && Array.isArray(score.notes) && score.notes.length > 0
  && score.notes.every(n => Number.isInteger(n.midi) && Number.isFinite(n.durationMs) && n.durationMs > 0 && Number.isFinite(n.gapMs) && n.gapMs >= 0);

function mini(item) {
  const width = item.length * 100, drums = item.kind === 'drums', notes = item.notes.filter(n => n.start < item.length);
  let marks = '';
  if (notes.length) {
    const high = drums ? DRUMS.length - 1 : Math.max(...notes.map(n => n.pitch)), low = drums ? 0 : Math.min(...notes.map(n => n.pitch));
    const span = Math.max(drums ? DRUMS.length : 8, high - low + 1), row = 100 / span, top = (span - (high - low + 1)) / 2;
    marks = notes.map(n => `<rect x="${n.start * 100}" y="${(top + (drums ? n.pitch : high - n.pitch)) * row}" width="${Math.max(6, Math.min(n.length, item.length - n.start) * 100 - 3)}" height="${Math.max(3, row - 2)}" rx="2"/>`).join('');
  }
  const fadeIn = Math.min(item.fadeIn, item.length) * 100, fadeOut = Math.min(item.fadeOut, item.length) * 100;
  const fades = (fadeIn ? `<polyline points="0,100 ${fadeIn},0"/>` : '') + (fadeOut ? `<polyline points="${width - fadeOut},0 ${width},100"/>` : '');
  return `<svg class="composer-mini" viewBox="0 0 ${width} 100" preserveAspectRatio="none" aria-hidden="true">${marks}${fades}</svg>`;
}

function createComposerViewer(root, { onFullScreen = () => {}, onClose = () => {}, loadFeatured = null } = {}) {
  root.classList.add('composer-viewer');
  root.innerHTML = `<div class="composer-head"><span>Composer</span><button class="composer-icon" data-action="fullscreen" title="Full screen" aria-label="Full screen">⤢</button><button class="composer-icon" data-action="shell-close" title="Close dashboard" aria-label="Close dashboard">×</button></div>
    <div class="composer-body" tabindex="-1"><div class="composer-bar"></div><div class="composer-message" role="status" hidden></div><div class="composer-dialog" hidden></div>
    <section class="composer-bench"></section><section class="composer-shelf"></section><section class="composer-arrange"></section><div class="composer-ghost" hidden></div></div>`;
  const $ = selector => root.querySelector(selector);
  const body = $('.composer-body'), bar = $('.composer-bar'), message = $('.composer-message'), dialog = $('.composer-dialog');
  const bench = $('.composer-bench'), shelf = $('.composer-shelf'), arrange = $('.composer-arrange'), ghost = $('.composer-ghost');
  const audio = createAudio();
  const draftChord = () => model.segment({ name: '', length: 1 });
  const draftBeat = () => model.segment({ name: 'Beat', kind: 'drums', instrument: 'drums', length: 4 });
  let project = model.emptyProject(), takes = 0;
  const ui = { tab: 'play', instrument: 'piano', octave: 3, hold: 0, zoom: 40, playhead: 0, loop: false, noteLength: 0.5,
    pitches: new Set(), chord: draftChord(), beat: draftBeat(), selected: null, note: -1 };
  let take = [], takeStart = 0, playing = null, frame = 0, drag = null, roll = null;
  const held = new Map();
  const snapshot = () => JSON.stringify({ bpm: project.bpm, tracks: project.tracks, clips: project.clips, segments: project.segments });
  let saved = snapshot();
  const dirty = () => snapshot() !== saved;
  const setMessage = text => { message.textContent = text; message.hidden = !text; };
  const selectedItem = () => ui.selected && (ui.selected.type === 'clip' ? project.clips : project.segments).find(item => item.id === ui.selected.id) || null;
  const target = () => ui.tab === 'build' ? ui.chord : ui.tab === 'beat' ? ui.beat : ui.tab === 'edit' ? selectedItem() : null;
  const firstMidi = () => (ui.octave + 1) * 12;
  const octaves = () => body.clientWidth >= 900 ? 3 : 2;

  // ---- Sound ----
  function audition(item, pitch) {
    if (item.kind === 'drums') audio.hit(pitch);
    else audio.noteOn(item.instrument, clamp(pitch + item.transpose, 0, 127), 0.35);
  }
  function stopTransport() {
    const was = playing;
    audio.stop(); playing = null; cancelAnimationFrame(frame); frame = 0;
    if (was && !was.preview) ui.playhead = was.from;
    renderBar(); movePlayhead();
  }
  function tick() {
    frame = 0;
    const seconds = audio.position();
    if (!playing || playing.preview || seconds == null) return;
    ui.playhead = playing.from + seconds * project.bpm / 60;
    movePlayhead(true);
    frame = requestAnimationFrame(tick);
  }
  function play() {
    const length = model.projectLength(project);
    if (!length) { renderBar(); movePlayhead(); return; }
    if (ui.playhead >= length) ui.playhead = 0;
    const from = ui.playhead;
    audio.play(model.schedule(project, from), (length - from) * 60 / project.bpm, () => {
      const again = ui.loop;
      playing = null; ui.playhead = again ? 0 : from;
      if (again) play(); else { renderBar(); movePlayhead(); }
    });
    playing = { from };
    renderBar(); cancelAnimationFrame(frame); frame = requestAnimationFrame(tick);
  }
  function preview(item) {
    if (playing) stopTransport();
    const lane = model.track('Preview');
    const once = { bpm: project.bpm, tracks: [lane], clips: [model.clipFromSegment(item, lane.id, 0)] };
    audio.play(model.schedule(once), item.length * 60 / project.bpm, () => { playing = null; renderBar(); });
    playing = { preview: true }; renderBar();
  }
  function releaseAll() { [...held.keys()].forEach(release); }
  function silenceAll() { releaseAll(); stopTransport(); audio.silenceLive(); }

  // ---- Live playing ----
  function press(midi, owner) {
    if (held.has(owner) || midi < model.MIN_PITCH || midi > model.MAX_PITCH) return;
    if (ui.tab === 'build') {
      if (ui.pitches.has(midi)) ui.pitches.delete(midi); else { ui.pitches.add(midi); audio.noteOn(ui.chord.instrument, midi, 0.35); }
      updateKeys(); renderChord();
      return;
    }
    const now = performance.now();
    if (!take.length && !held.size) takeStart = now;
    const fixed = ui.hold > 0 ? ui.hold * 60000 / project.bpm : null;
    const event = { pitch: midi, startMs: now - takeStart, durationMs: fixed };
    held.set(owner, { midi, event, fixed, voice: audio.noteOn(ui.instrument, midi, fixed == null ? null : fixed / 1000) });
    if (fixed != null) { take.push(event); renderShelf(); }
    updateKeys();
  }
  function release(owner) {
    const hold = held.get(owner);
    if (!hold) return;
    held.delete(owner);
    if (hold.fixed == null) {
      audio.noteOff(hold.voice);
      hold.event.durationMs = Math.max(30, performance.now() - takeStart - hold.event.startMs);
      take.push(hold.event); renderShelf();
    }
    updateKeys();
  }
  function updateKeys() {
    const down = new Set([...held.values()].map(hold => hold.midi));
    bench.querySelectorAll('.composer-key').forEach(key => {
      const midi = Number(key.dataset.midi);
      key.classList.toggle('is-down', down.has(midi));
      key.classList.toggle('is-picked', ui.tab === 'build' && ui.pitches.has(midi));
    });
  }

  // ---- Rendering ----
  const option = (value, label, current) => `<option value="${value}"${String(value) === String(current) ? ' selected' : ''}>${esc(label)}</option>`;
  const soundSelect = current => `<label class="composer-field"><span>Sound</span><select data-field="instrument">${INSTRUMENTS.map(i => option(i.id, i.name, current)).join('')}</select></label>`;
  // − and ＋ walk the common values; the number itself can be typed for anything else.
  const stepper = (label, field, value, unit = 'beats') => `<span class="composer-field composer-stepper"><span>${label}</span><button data-action="step" data-step="-1" aria-label="${label} down">−</button><input type="text" inputmode="decimal" data-field="${field}" value="${Number(Number(value).toFixed(3))}" aria-label="${label}"><button data-action="step" data-step="1" aria-label="${label} up">＋</button><span>${unit}</span></span>`;
  const slider = (label, field, value, max, step, min = 0) => `<label class="composer-slider"><span>${label}</span><input type="range" data-field="${field}" min="${min}" max="${max}" step="${step}" value="${value}"><output>${sliderText(field, value)}</output></label>`;
  const sliderText = (field, value) => field === 'pan' ? (Math.abs(value) < 0.05 ? 'Centre' : `${value < 0 ? 'Left' : 'Right'} ${Math.round(Math.abs(value) * 100)}%`)
    : field === 'fadeIn' || field === 'fadeOut' ? (value ? beats(value) : 'Off') : `${Math.round(value * 100)}%`;
  const settings = item => slider('Volume', 'gain', item.gain, 1.5, 0.05) + slider('Fade in', 'fadeIn', item.fadeIn, item.length, STEP) + slider('Fade out', 'fadeOut', item.fadeOut, item.length, STEP)
    + slider('Reverb', 'reverb', item.reverb, 1, 0.05) + slider('Echo', 'echo', item.echo, 1, 0.05) + slider('Brightness', 'tone', item.tone, 1, 0.05) + slider('Left / right', 'pan', item.pan, 1, 0.1, -1);

  function renderBar() {
    bar.innerHTML = `<strong class="composer-name">${esc(project.name || 'Untitled')}${dirty() ? ' *' : ''}</strong>
      <button data-action="new">New</button><button data-action="load">Load</button><button data-action="save">Save</button><button data-action="save-as">Save as</button>
      <span class="composer-spacer"></span>
      <button data-action="rewind" title="Back to start" aria-label="Back to start">⏮</button>
      <button class="composer-primary" data-action="play"${model.projectLength(project) || playing ? '' : ' disabled'}>${playing ? '■ Stop' : '▶ Play'}</button>
      <button data-action="loop" aria-pressed="${ui.loop}">Loop</button>
      ${stepper('Tempo', 'bpm', project.bpm, 'bpm')}
      <button data-action="zoom" data-step="-8" title="Zoom out" aria-label="Zoom out">−</button><button data-action="zoom" data-step="8" title="Zoom in" aria-label="Zoom in">＋</button>`;
  }

  function pianoHtml() {
    let html = '';
    for (let o = 0; o < octaves(); o++) {
      html += '<div class="composer-octave">';
      let white = 0;
      for (let pc = 0; pc < 12; pc++) {
        const midi = firstMidi() + o * 12 + pc, black = isBlack(midi), hint = KEYS[midi - firstMidi()] || '';
        html += `<button type="button" tabindex="-1" class="composer-key ${black ? 'black' : 'white'}" data-midi="${midi}" aria-label="${pitchName(midi)}"${black ? ` style="left:${white / 7 * 100}%"` : ''}><kbd>${hint.toUpperCase()}</kbd>${pitchName(midi)}</button>`;
        if (!black) white++;
      }
      html += '</div>';
    }
    return `<div class="composer-piano" aria-label="Piano">${html}</div>`;
  }
  const octaveHtml = () => `<span class="composer-octaves"><button data-action="octave" data-step="-1" aria-label="Lower octave"${ui.octave <= 1 ? ' disabled' : ''}>‹</button><span>C${ui.octave} – B${ui.octave + octaves() - 1}</span><button data-action="octave" data-step="1" aria-label="Higher octave"${ui.octave + octaves() > 6 ? ' disabled' : ''}>›</button></span>`;
  const lengthHtml = item => `${stepper('Length', 'length', item.length)}<span class="composer-faint">${Math.round(item.length * 60000 / project.bpm)} ms</span>`;

  function rollHtml(item) {
    const drums = item.kind === 'drums', rows = [];
    if (drums) DRUMS.forEach((_, index) => rows.push(index));
    else {
      const pitches = item.notes.map(n => n.pitch);
      const high = clamp(Math.max(72, ...pitches.map(p => p + 3)), 0, 127), low = clamp(Math.min(48, ...pitches.map(p => p - 3)), 0, 127);
      for (let pitch = high; pitch >= low; pitch--) rows.push(pitch);
    }
    const rowHeight = drums ? 24 : 14, px = clamp(Math.floor((bench.clientWidth - 110) / item.length), 48, drums ? 400 : 240);
    roll = { item, rows, rowHeight, px };
    const keys = rows.map(row => `<div class="composer-roll-key${!drums && isBlack(row) ? ' black' : ''}" data-row="${row}">${drums ? DRUMS[row].name : pitchName(row)}</div>`).join('');
    const stripes = rows.map((row, index) => !drums && isBlack(row) ? `<i style="top:${index * rowHeight}px"></i>` : '').join('');
    return `<div class="composer-roll ${item.kind}" style="--beat:${px}px;--row:${rowHeight}px"><div class="composer-roll-keys">${keys}</div>
      <div class="composer-roll-grid" style="width:${item.length * px}px;height:${rows.length * rowHeight}px">${stripes}${item.notes.map((note, index) => noteHtml(note, index)).join('')}</div></div>`;
  }
  function noteStyle(note) {
    const row = roll.rows.indexOf(note.pitch);
    return `left:${note.start * roll.px}px;top:${row * roll.rowHeight}px;width:${Math.max(5, note.length * roll.px - 1)}px`;
  }
  const noteHtml = (note, index) => roll.rows.includes(note.pitch) ? `<b class="composer-note${index === ui.note ? ' is-selected' : ''}" data-note="${index}" style="${noteStyle(note)}"></b>` : '';

  function renderChord() {
    const chosen = [...ui.pitches].sort((a, b) => a - b);
    const row = bench.querySelector('.composer-chord');
    if (!row) return;
    row.innerHTML = `<span class="composer-chips">${chosen.length ? chosen.map(midi => `<button data-action="unpick" data-midi="${midi}" title="Remove ${pitchName(midi)}">${pitchName(midi)} ×</button>`).join('') : '<span class="composer-faint">Pick keys</span>'}</span>
      <span class="composer-spacer"></span><button data-action="preview"${chosen.length ? '' : ' disabled'}>▶ Preview</button><button class="composer-primary" data-action="create"${chosen.length ? '' : ' disabled'}>Create segment</button>`;
  }
  function renderBench() {
    const scroll = bench.querySelector('.composer-roll');
    const keep = scroll && roll && roll.item === target() ? [scroll.scrollLeft, scroll.scrollTop] : null;
    const item = target();
    if (ui.tab === 'edit' && !item) ui.tab = 'play';
    const tab = (id, label) => `<button role="tab" data-action="tab" data-tab="${id}" aria-selected="${ui.tab === id}"${id === 'edit' && !selectedItem() ? ' disabled' : ''}>${label}</button>`;
    let panel = '';
    if (ui.tab === 'play') {
      panel = `<div class="composer-row">${soundSelect(ui.instrument)}${octaveHtml()}
        <label class="composer-field"><span>Note length</span><select data-field="hold">${option(0, 'As played', ui.hold)}${LENGTHS.map(([value, label]) => option(value, `${label} beat${value > 1 ? 's' : ''}`, ui.hold)).join('')}</select></label></div>${pianoHtml()}`;
    } else if (ui.tab === 'build') {
      panel = `<div class="composer-row">${soundSelect(item.instrument)}${lengthHtml(item)}${octaveHtml()}</div><div class="composer-row">${settings(item)}</div>
        <div class="composer-row composer-chord"></div>${pianoHtml()}`;
    } else if (ui.tab === 'beat') {
      panel = `<div class="composer-row"><span>Bars</span><span class="composer-chips">${[1, 2, 4].map(bars => `<button data-action="length" data-value="${bars * 4}" aria-pressed="${item.length === bars * 4}">${bars}</button>`).join('')}</span>
        ${slider('Volume', 'gain', item.gain, 1.5, 0.05)}${slider('Reverb', 'reverb', item.reverb, 1, 0.05)}${slider('Echo', 'echo', item.echo, 1, 0.05)}
        <span class="composer-spacer"></span><button data-action="preview"${item.notes.length ? '' : ' disabled'}>▶ Preview</button><button data-action="clear-beat"${item.notes.length ? '' : ' disabled'}>Clear</button><button class="composer-primary" data-action="create"${item.notes.length ? '' : ' disabled'}>Create segment</button></div>${rollHtml(item)}`;
    } else {
      const clip = ui.selected.type === 'clip', note = item.notes[ui.note];
      panel = `<div class="composer-row"><label class="composer-field"><span>Name</span><input type="text" data-field="name" value="${esc(item.name)}"></label>${item.kind === 'drums' ? '' : soundSelect(item.instrument)}
        ${item.kind === 'drums' ? '' : `<span class="composer-octaves" title="Transpose"><button data-action="transpose" data-step="-1" aria-label="Lower pitch">♭</button><span>${item.transpose > 0 ? '+' : ''}${item.transpose} st</span><button data-action="transpose" data-step="1" aria-label="Raise pitch">♯</button></span>`}
        ${stepper('Length', 'length', item.length)}
        <span class="composer-spacer"></span><button data-action="preview">▶ Preview</button><button data-action="duplicate">Duplicate</button>${clip ? '<button data-action="split" title="Cut this clip in two at the playhead, or in the middle">Split</button><button data-action="keep-clip">Keep as segment</button>' : '<button data-action="seg-add">Add to composition</button>'}<button data-action="delete">Delete</button></div>
        <div class="composer-row">${settings(item)}</div>
${rollHtml(item)}
        ${note && item.kind !== 'drums' ? `<div class="composer-row"><strong>${pitchName(note.pitch)}</strong>${stepper('Start', 'note-start', note.start, 'beat')}${stepper('Length', 'note-length', note.length)}<span class="composer-faint">${Math.round(note.length * 60000 / project.bpm)} ms</span><button data-action="note-delete">Delete note</button></div>` : ''}`;
    }
    bench.innerHTML = `<div class="composer-tabs" role="tablist">${tab('play', 'Play')}${tab('build', 'Build')}${tab('beat', 'Beat')}${tab('edit', 'Edit')}</div>${panel}`;
    renderChord(); updateKeys();
    const fresh = bench.querySelector('.composer-roll');
    if (fresh) {
      if (keep) [fresh.scrollLeft, fresh.scrollTop] = keep;
      else if (roll.item.kind === 'notes') {
        // Start on the written notes, or around middle C for an empty phrase.
        const pitches = roll.item.notes.map(n => n.pitch), middle = pitches.length ? (Math.max(...pitches) + Math.min(...pitches)) / 2 : 62;
        fresh.scrollTop = roll.rows.indexOf(Math.round(middle)) * roll.rowHeight - fresh.clientHeight / 2;
      }
    }
  }

  function cardHtml(item) {
    const chosen = ui.selected?.type === 'segment' && ui.selected.id === item.id;
    const sound = item.kind === 'drums' ? 'Drums' : INSTRUMENTS.find(i => i.id === item.instrument)?.name || 'Piano';
    return `<div class="composer-seg ${item.kind}${chosen ? ' is-selected' : ''}" data-segment="${item.id}"><div class="composer-seg-top"><span class="composer-seg-name">${esc(item.name)}</span>
      <button data-action="seg-preview" title="Play" aria-label="Play ${esc(item.name)}">▶</button><button data-action="seg-add" title="Add to composition" aria-label="Add ${esc(item.name)} to composition">＋</button><button data-action="seg-delete" title="Delete" aria-label="Delete ${esc(item.name)}">×</button></div>
      ${mini(item)}<div class="composer-seg-meta">${sound} · ${beats(item.length)}</div></div>`;
  }
  function renderShelf() {
    let live = '';
    if (take.length) {
      const notes = model.takeToNotes(take, project.bpm);
      live = `<div class="composer-seg take"><div class="composer-seg-top"><span class="composer-seg-name">Just played</span></div>${mini({ kind: 'notes', notes, length: model.fitLength(notes), fadeIn: 0, fadeOut: 0 })}
        <div class="composer-seg-actions"><button class="composer-primary" data-action="keep-take">Keep</button><button data-action="clear-take">Clear</button></div></div>`;
    }
    const keep = shelf.querySelector('.composer-segs')?.scrollLeft || 0;
    shelf.innerHTML = `<div class="composer-section-head"><strong>Segments</strong></div><div class="composer-segs">${live}${project.segments.map(cardHtml).join('')}</div>`;
    shelf.querySelector('.composer-segs').scrollLeft = keep;
  }

  const HEAD = 208;
  function renderArrange() {
    const scroller = arrange.querySelector('.composer-lanes'), keep = scroller ? scroller.scrollLeft : 0;
    const total = Math.max(model.projectLength(project) + 8, 32), width = total * ui.zoom;
    let ruler = '';
    for (let beat = 0; beat < total; beat += 4) ruler += `<span style="left:${beat * ui.zoom}px">${beat / 4 + 1}</span>`;
    const tracks = project.tracks.map((t, index) => `<div class="composer-track"><div class="composer-track-head">
        <input type="text" class="composer-track-name" data-field="track-name" data-track="${t.id}" value="${esc(t.name)}" aria-label="Track name">
        <input type="range" data-field="track-volume" data-track="${t.id}" min="0" max="1.5" step="0.05" value="${t.volume}" aria-label="${esc(t.name)} volume" title="Volume">
        <button data-action="mute" data-track="${t.id}" aria-pressed="${t.mute}" title="Mute" aria-label="Mute ${esc(t.name)}">M</button><button data-action="solo" data-track="${t.id}" aria-pressed="${t.solo}" title="Solo" aria-label="Solo ${esc(t.name)}">S</button>
        ${project.tracks.length > 1 ? `<button data-action="track-delete" data-track="${t.id}" title="Delete track" aria-label="Delete ${esc(t.name)}">×</button>` : ''}</div>
      <div class="composer-lane" data-track="${t.id}" style="width:${width}px">${!project.clips.length && !index ? '<span class="composer-faint composer-lane-empty">Drag a segment here</span>' : ''}${project.clips.filter(clip => clip.trackId === t.id).map(clip =>
        `<div class="composer-clip ${clip.kind}${ui.selected?.type === 'clip' && ui.selected.id === clip.id ? ' is-selected' : ''}" data-clip="${clip.id}" style="left:${clip.start * ui.zoom}px;width:${clip.length * ui.zoom}px" title="${esc(clip.name)}"><span>${esc(clip.name)}</span>${mini(clip)}</div>`).join('')}</div></div>`).join('');
    arrange.innerHTML = `<div class="composer-section-head"><strong>Composition</strong><button data-action="add-track">＋ Track</button></div>
      <div class="composer-lanes" style="--zoom:${ui.zoom}px"><div class="composer-track composer-ruler-row"><div class="composer-track-head"></div><div class="composer-ruler" style="width:${width}px">${ruler}</div></div>${tracks}<div class="composer-playhead"></div></div>`;
    arrange.querySelector('.composer-lanes').scrollLeft = keep;
    movePlayhead();
  }
  function movePlayhead(follow = false) {
    const line = arrange.querySelector('.composer-playhead'), scroller = arrange.querySelector('.composer-lanes');
    if (!line) return;
    const x = HEAD + ui.playhead * ui.zoom;
    line.style.left = `${x}px`;
    if (follow && (x > scroller.scrollLeft + scroller.clientWidth - 24 || x < scroller.scrollLeft + HEAD)) scroller.scrollLeft = x - HEAD - 24;
  }
  function render() { renderBar(); renderBench(); renderShelf(); renderArrange(); }

  // ---- Editing ----
  function select(type, id, edit = true) {
    ui.selected = { type, id }; ui.note = -1;
    if (edit) ui.tab = 'edit';
    render();
  }
  function addClip(item, trackId, start) {
    const clip = model.clipFromSegment(item, trackId, start);
    project.clips.push(clip);
    return clip;
  }
  // Without a drop position a segment goes after the last clip of the track that already holds its kind.
  function appendSegment(item) {
    const home = project.tracks.find(t => project.clips.some(clip => clip.trackId === t.id && clip.kind === item.kind))
      || project.tracks.find(t => !project.clips.some(clip => clip.trackId === t.id)) || project.tracks[0];
    ui.selected = { type: 'clip', id: addClip(item, home.id, model.trackEnd(project, home.id)).id }; ui.note = -1;
    render();
  }
  function setLength(item, value) {
    item.length = Math.max(STEP, value);
    item.fadeIn = Math.min(item.fadeIn, item.length); item.fadeOut = Math.min(item.fadeOut, item.length);
    if (item === ui.chord) return;
    if (item.kind === 'drums') item.notes = item.notes.filter(note => note.start < item.length);
  }
  function removeSelection() {
    const item = selectedItem();
    if (!item) return;
    const list = ui.selected.type === 'clip' ? project.clips : project.segments;
    list.splice(list.indexOf(item), 1);
    ui.selected = null; ui.note = -1; ui.tab = 'play'; render();
  }
  function applyField(input, commit) {
    const field = input.dataset.field, item = target(), value = ['name', 'track-name', 'instrument'].includes(field) ? input.value : Number(input.value);
    const t = input.dataset.track && project.tracks.find(candidate => candidate.id === input.dataset.track);
    if (typeof value === 'number' && !Number.isFinite(value)) { render(); return; }
    if (field === 'bpm') { if (playing) stopTransport(); project.bpm = clamp(Math.round(value), 30, 300); }
    else if (field === 'hold') ui.hold = value;
    else if (field === 'instrument') { if (item) item.instrument = value; else ui.instrument = value; }
    else if (field === 'track-name' && t) t.name = value.trim() || t.name;
    else if (field === 'track-volume' && t) { t.volume = value; audio.setTrackVolume(t.id, model.audibleVolume(project, t)); }
    else if (!item) return;
    else if (field === 'name') item.name = value.trim() || item.name;
    else if (field === 'length') setLength(item, snap(value));
    else if (field === 'note-start' && item.notes[ui.note]) item.notes[ui.note].start = Math.max(0, value);
    else if (field === 'note-length' && item.notes[ui.note]) item.notes[ui.note].length = Math.max(0.05, value);
    else if (['gain', 'fadeIn', 'fadeOut', 'reverb', 'echo', 'tone', 'pan'].includes(field)) item[field] = value;
    if (field.startsWith('note-') && item.notes[ui.note]) item.length = Math.max(item.length, model.fitLength([item.notes[ui.note]]));
    if (commit) { if (gesture) pending = true; else render(); return; }
    // While a slider moves, keep it in place and refresh everything around it.
    const output = input.parentElement.querySelector('output');
    if (output) output.textContent = sliderText(field, value);
    renderBar(); renderShelf(); if (field !== 'track-volume') renderArrange();
  }

  // ---- Saving ----
  function showDialog(title, build) {
    dialog.replaceChildren(); dialog.hidden = false;
    const heading = document.createElement('strong'); heading.textContent = title; dialog.append(heading); build(dialog);
  }
  function closeDialog() { dialog.hidden = true; dialog.replaceChildren(); }
  const button = (label, onClick) => { const b = document.createElement('button'); b.type = 'button'; b.textContent = label; b.onclick = onClick; return b; };
  function stored(prefix, valid) {
    const result = [];
    for (let i = 0; i < localStorage.length; i++) {
      const key = localStorage.key(i);
      if (!key || !key.startsWith(prefix)) continue;
      try { const item = JSON.parse(localStorage.getItem(key)); if (valid(item)) result.push(item); } catch (_) {}
    }
    return result.sort((a, b) => a.name.localeCompare(b.name));
  }
  function write(id, name, done) {
    try {
      localStorage.setItem(PREFIX + id, JSON.stringify({ id, name, bpm: project.bpm, tracks: project.tracks, clips: project.clips, segments: project.segments }));
      project.id = id; project.name = name; saved = snapshot(); closeDialog(); setMessage('Saved in this browser.'); renderBar(); done?.();
    } catch (_) { setMessage('Could not save. Your work is still open.'); }
  }
  function save(asNew, done) {
    if (!asNew && project.id) { write(project.id, project.name, done); return; }
    showDialog(asNew ? 'Save as' : 'Name this composition', box => {
      const input = document.createElement('input'); input.type = 'text'; input.placeholder = 'Composition name'; input.value = asNew ? '' : project.name; input.setAttribute('aria-label', 'Composition name');
      const submit = () => {
        const name = input.value.trim();
        if (!name) { setMessage('Enter a name.'); input.focus(); return; }
        let names;
        try { names = stored(PREFIX, model.validProject); } catch (_) { setMessage('Could not save. Your work is still open.'); return; }
        if (names.some(item => item.name.toLocaleLowerCase() === name.toLocaleLowerCase())) { setMessage('That name already exists. Choose another name.'); return; }
        write(model.newId(), name, done);
      };
      input.onkeydown = event => { if (event.key === 'Enter') submit(); };
      box.append(input, button('Save', submit), button('Cancel', closeDialog)); input.focus();
    });
  }
  function protect(next) {
    if (!dirty()) { next(); return; }
    showDialog('Save changes before continuing?', box => box.append(
      button('Save', () => { closeDialog(); save(false, next); }), button('Discard', () => { closeDialog(); next(); }), button('Cancel', closeDialog)));
  }
  function load(next) {
    silenceAll();
    project = next; saved = snapshot(); take = []; ui.selected = null; ui.note = -1; ui.playhead = 0;
    if (ui.tab === 'edit') ui.tab = 'play';
    closeDialog(); setMessage(''); render();
  }
  async function loadList() {
    let projects = [], melodies = [];
    try { projects = stored(PREFIX, model.validProject); melodies = stored(MELODY_PREFIX, validMelody); } catch (_) { setMessage('Could not read saved compositions. Your work is still open.'); }
    if (loadFeatured) {
      const featured = await loadFeatured().catch(() => null);
      if (validMelody(featured) && !melodies.some(item => item.id === featured.id)) melodies.push(featured);
    }
    showDialog('Load a composition', box => {
      const list = document.createElement('div'); list.className = 'composer-load-list';
      projects.forEach(item => list.append(button(item.name, () => protect(() => load(item)))));
      melodies.forEach(item => list.append(button(`${item.name} · Melody`, () => protect(() => load(model.melodyToProject(item))))));
      if (!list.children.length) { const none = document.createElement('span'); none.className = 'composer-faint'; none.textContent = 'Nothing saved yet.'; box.append(none); }
      box.append(list, button('Cancel', closeDialog));
    });
  }

  // Redrawing removes the focused control; keep the computer keys working without taking focus from the host.
  function refocus() { if (!root.hidden && document.activeElement === document.body) body.focus({ preventScroll: true }); }

  // ---- Actions ----
  root.addEventListener('click', event => {
    const control = event.target.closest('button[data-action]');
    if (!control || control.disabled) return;
    const action = control.dataset.action, item = target(), step = Number(control.dataset.step);
    const card = control.closest('[data-segment]'), segment = card && project.segments.find(s => s.id === card.dataset.segment);
    const t = control.dataset.track && project.tracks.find(candidate => candidate.id === control.dataset.track);
    if (action === 'fullscreen') onFullScreen();
    else if (action === 'shell-close') { silenceAll(); onClose(); }
    else if (action === 'play') { if (playing) stopTransport(); else play(); }
    else if (action === 'rewind') { if (playing) stopTransport(); ui.playhead = 0; movePlayhead(true); }
    else if (action === 'loop') { ui.loop = !ui.loop; renderBar(); }
    else if (action === 'zoom') { ui.zoom = clamp(ui.zoom + step, 16, 96); renderArrange(); }
    else if (action === 'new') protect(() => load(model.emptyProject()));
    else if (action === 'load') loadList();
    else if (action === 'save') save(false);
    else if (action === 'save-as') save(true);
    else if (action === 'tab') { releaseAll(); ui.tab = control.dataset.tab; ui.note = -1; renderBench(); }
    else if (action === 'octave') { releaseAll(); ui.octave = clamp(ui.octave + step, 1, 7 - octaves()); renderBench(); }
    else if (action === 'unpick') { ui.pitches.delete(Number(control.dataset.midi)); updateKeys(); renderChord(); }
    else if (action === 'length' && item) { setLength(item, Number(control.dataset.value)); renderBench(); renderShelf(); renderArrange(); }
    else if (action === 'transpose' && item) { item.transpose = clamp(item.transpose + step, -48, 48); render(); }
    else if (action === 'preview' && item) preview(ui.tab === 'build' ? model.chordSegment([...ui.pitches], item.length, item) : item);
    else if (action === 'clear-beat') { ui.beat.notes = []; renderBench(); }
    else if (action === 'create' && item) {
      const made = ui.tab === 'build' ? model.chordSegment([...ui.pitches], item.length, item)
        : model.segment({ ...item, name: `Beat ${project.segments.filter(s => s.kind === 'drums').length + 1}` });
      project.segments.unshift(made); ui.selected = { type: 'segment', id: made.id }; ui.note = -1;
      if (ui.tab === 'build') { ui.pitches.clear(); ui.chord = model.segment({ ...ui.chord, name: '', notes: [] }); } else ui.beat = draftBeat();
      render(); shelf.querySelector('.composer-segs').scrollLeft = 0;
    }
    else if (action === 'keep-take') {
      const notes = model.takeToNotes(take, project.bpm);
      const made = model.segment({ name: `Take ${++takes}`, instrument: ui.instrument, notes });
      take = []; project.segments.unshift(made); ui.selected = { type: 'segment', id: made.id }; ui.note = -1; render();
    }
    else if (action === 'clear-take') { take = []; renderShelf(); }
    else if (action === 'seg-preview' && segment) preview(segment);
    else if (action === 'seg-add' && (segment || item)) appendSegment(segment || item);
    else if (action === 'seg-delete' && segment) { project.segments.splice(project.segments.indexOf(segment), 1); if (ui.selected?.id === segment.id) ui.selected = null; render(); }
    else if (action === 'duplicate' && item) {
      if (ui.selected.type === 'clip') select('clip', addClip(item, item.trackId, item.start + item.length).id);
      else { const copy = model.segment({ ...item, name: `${item.name} copy` }); project.segments.splice(project.segments.indexOf(item) + 1, 0, copy); select('segment', copy.id); }
    }
    else if (action === 'step') {
      // Tempo moves by 5, a start by one grid step, and lengths walk the common note lengths.
      const input = control.parentElement.querySelector('input'), field = input.dataset.field, value = Number(input.value) || 0;
      const ladder = [0.25, 0.5, 1, 2, 3, 4, 8, 16];
      const next = field === 'bpm' ? value + step * 5 : field === 'note-start' ? Math.max(0, value + step * STEP)
        : step > 0 ? ladder.find(length => length > value + 1e-9) ?? value + 4 : [...ladder].reverse().find(length => length < value - 1e-9) ?? ladder[0];
      input.value = next; applyField(input, true);
    }
    else if (action === 'split' && item && ui.selected.type === 'clip') {
      const inside = ui.playhead - item.start, at = inside > 0 && inside < item.length ? snap(inside) : snap(item.length / 2);
      if (at > 0 && at < item.length) {
        const parts = model.splitClip(item, at);
        project.clips.splice(project.clips.indexOf(item), 1, ...parts);
        ui.selected = { type: 'clip', id: parts[0].id }; ui.note = -1; render();
      }
    }
    else if (action === 'keep-clip' && item) { project.segments.unshift(model.segment(item)); render(); }
    else if (action === 'delete') removeSelection();
    else if (action === 'note-delete' && item) { item.notes.splice(ui.note, 1); ui.note = -1; render(); }
    else if (action === 'add-track') { project.tracks.push(model.track(`Track ${project.tracks.length + 1}`)); render(); }
    else if ((action === 'mute' || action === 'solo') && t) {
      t[action] = !t[action];
      project.tracks.forEach(each => audio.setTrackVolume(each.id, model.audibleVolume(project, each)));
      renderBar(); renderArrange();
    }
    else if (action === 'track-delete' && t) {
      project.clips = project.clips.filter(clip => clip.trackId !== t.id);
      project.tracks.splice(project.tracks.indexOf(t), 1);
      if (!selectedItem()) ui.selected = null;
      render();
    }
    refocus();
  });
  root.addEventListener('input', event => { if (event.target.dataset.field && event.target.type === 'range') applyField(event.target, false); });
  root.addEventListener('change', event => { if (event.target.dataset.field) { applyField(event.target, true); refocus(); } });
  // Leaving a field by pressing something else commits it mid-press; the redraw waits for the press to end.
  let gesture = false, pending = false;
  root.addEventListener('pointerdown', () => { gesture = true; }, true);
  const endGesture = () => {
    // A release can reach the window after a press anywhere on the page.
    if (!gesture) return;
    setTimeout(() => {
      gesture = false;
      if (pending) { pending = false; render(); }
      refocus();
    });
  };
  window.addEventListener('pointerup', endGesture);
  window.addEventListener('pointercancel', endGesture);

  // ---- Keyboard ----
  body.addEventListener('keydown', event => {
    if (event.target.closest('input, select, textarea') || event.ctrlKey || event.metaKey || event.altKey) return;
    const key = event.key.toLowerCase(), semitone = KEYS.indexOf(key);
    if (key === ' ' && event.target.closest('button')) return;
    if (key === ' ') { event.preventDefault(); if (!event.repeat) { if (playing) stopTransport(); else play(); } }
    else if (key === 'delete' || key === 'backspace') {
      const item = target();
      if (ui.tab === 'edit' && item && item.notes[ui.note]) { item.notes.splice(ui.note, 1); ui.note = -1; render(); } else if (ui.tab === 'edit' && ui.selected?.type === 'clip') removeSelection();
    }
    else if (ui.tab === 'beat' && key >= '1' && key <= String(DRUMS.length)) { if (!event.repeat) audio.hit(Number(key) - 1); }
    else if (ui.tab !== 'play' && ui.tab !== 'build') return;
    else if (key === 'z' || key === 'x') { if (!event.repeat) { releaseAll(); ui.octave = clamp(ui.octave + (key === 'x' ? 1 : -1), 1, 7 - octaves()); renderBench(); } }
    else if (semitone >= 0) { event.preventDefault(); if (!event.repeat) press(firstMidi() + semitone, `key:${event.code}`); }
  });
  // A key can come up after focus has left the card, so releases are heard everywhere.
  window.addEventListener('keyup', event => release(`key:${event.code}`));
  window.addEventListener('blur', silenceAll);
  document.addEventListener('visibilitychange', () => { if (document.hidden) silenceAll(); });

  // ---- Pointer: piano and note grid ----
  bench.addEventListener('pointerdown', event => {
    if (event.button !== 0) return;
    const key = event.target.closest('.composer-key');
    if (key) {
      event.preventDefault(); body.focus({ preventScroll: true });
      key.parentElement.parentElement.setPointerCapture(event.pointerId);
      press(Number(key.dataset.midi), `pointer:${event.pointerId}`);
      return;
    }
    const label = event.target.closest('.composer-roll-key');
    if (label && roll) { audition(roll.item, Number(label.dataset.row)); return; }
    const grid = event.target.closest('.composer-roll-grid');
    if (!grid || !roll) return;
    event.preventDefault(); body.focus({ preventScroll: true });
    const item = roll.item, drums = item.kind === 'drums', bounds = grid.getBoundingClientRect();
    let element = event.target.closest('[data-note]'), created = false;
    if (!element) {
      const row = clamp(Math.floor((event.clientY - bounds.top) / roll.rowHeight), 0, roll.rows.length - 1);
      const note = { pitch: roll.rows[row], start: Math.floor((event.clientX - bounds.left) / roll.px / STEP) * STEP, length: drums ? STEP : ui.noteLength, velocity: 1 };
      item.notes.push(note); created = true;
      grid.insertAdjacentHTML('beforeend', noteHtml(note, item.notes.length - 1));
      element = grid.lastElementChild;
    }
    const index = Number(element.dataset.note), note = item.notes[index];
    grid.querySelectorAll('.is-selected').forEach(other => other.classList.remove('is-selected'));
    element.classList.add('is-selected'); ui.note = index;
    audition(item, note.pitch);
    const resize = !drums && !created && event.clientX > element.getBoundingClientRect().right - 7;
    drag = { type: 'note', pointer: event.pointerId, element, note, created, resize, x: event.clientX, y: event.clientY, start: note.start, length: note.length, row: roll.rows.indexOf(note.pitch), moved: false };
    grid.setPointerCapture(event.pointerId);
  });
  bench.addEventListener('pointermove', event => {
    if (!drag || drag.type !== 'note' || drag.pointer !== event.pointerId) return;
    const dx = snap((event.clientX - drag.x) / roll.px), dy = Math.round((event.clientY - drag.y) / roll.rowHeight), note = drag.note;
    const start = drag.resize ? drag.start : Math.max(0, drag.start + dx), length = drag.resize ? Math.max(STEP, drag.length + dx) : drag.length;
    const pitch = drag.resize ? note.pitch : roll.rows[clamp(drag.row + dy, 0, roll.rows.length - 1)];
    if (start === note.start && length === note.length && pitch === note.pitch) return;
    if (pitch !== note.pitch) audition(roll.item, pitch);
    Object.assign(note, { start, length, pitch }); drag.moved = true;
    drag.element.style.cssText = noteStyle(note);
  });
  function endNoteDrag(event) {
    if (event.target.closest?.('.composer-piano') || held.has(`pointer:${event.pointerId}`)) release(`pointer:${event.pointerId}`);
    if (!drag || drag.type !== 'note' || drag.pointer !== event.pointerId) return;
    const { note, created, moved } = drag, item = roll.item;
    drag = null;
    if (item.kind === 'drums') {
      // A plain click on a hit removes it; a second hit on the same step is the same hit.
      const twin = item.notes.find(other => other !== note && other.pitch === note.pitch && other.start === note.start);
      if ((!created && !moved) || twin || note.start >= item.length) { item.notes.splice(item.notes.indexOf(note), 1); ui.note = -1; }
    } else {
      ui.noteLength = note.length;
      item.length = Math.max(item.length, model.fitLength([note]));
    }
    render();
  }
  bench.addEventListener('pointerup', endNoteDrag);
  bench.addEventListener('pointercancel', endNoteDrag);
  bench.addEventListener('lostpointercapture', event => release(`pointer:${event.pointerId}`));

  // ---- Pointer: segments and clips ----
  const laneAt = event => document.elementFromPoint(event.clientX, event.clientY)?.closest('.composer-lane') || null;
  const laneBeat = (lane, x) => Math.max(0, snap((x - lane.getBoundingClientRect().left) / ui.zoom));
  shelf.addEventListener('pointerdown', event => {
    const card = event.target.closest('[data-segment]');
    if (!card || event.button !== 0 || event.target.closest('button')) return;
    const bounds = card.getBoundingClientRect();
    drag = { type: 'segment', pointer: event.pointerId, id: card.dataset.segment, x: event.clientX, y: event.clientY, dx: Math.min(event.clientX - bounds.left, 20), moved: false };
    shelf.setPointerCapture(event.pointerId);
  });
  shelf.addEventListener('pointermove', event => {
    if (!drag || drag.type !== 'segment' || drag.pointer !== event.pointerId) return;
    if (!drag.moved && Math.hypot(event.clientX - drag.x, event.clientY - drag.y) < 6) return;
    const item = project.segments.find(s => s.id === drag.id), frameBounds = body.getBoundingClientRect();
    if (!drag.moved) { drag.moved = true; ghost.className = `composer-ghost composer-clip ${item.kind}`; ghost.innerHTML = `<span>${esc(item.name)}</span>${mini(item)}`; ghost.style.width = `${item.length * ui.zoom}px`; ghost.hidden = false; }
    ghost.style.left = `${event.clientX - frameBounds.left - drag.dx + body.scrollLeft}px`;
    ghost.style.top = `${event.clientY - frameBounds.top - 18 + body.scrollTop}px`;
    const lane = laneAt(event);
    arrange.querySelectorAll('.composer-lane').forEach(each => each.classList.toggle('is-target', each === lane));
  });
  function endSegmentDrag(event) {
    if (!drag || drag.type !== 'segment' || drag.pointer !== event.pointerId) return;
    const { id, moved, dx } = drag, item = project.segments.find(s => s.id === id), lane = moved && event.type === 'pointerup' ? laneAt(event) : null;
    drag = null; ghost.hidden = true;
    if (lane && item) { ui.selected = { type: 'clip', id: addClip(item, lane.dataset.track, laneBeat(lane, event.clientX - dx)).id }; ui.note = -1; render(); }
    else if (!moved && item && event.type === 'pointerup') select('segment', id);
    else renderArrange();
  }
  shelf.addEventListener('pointerup', endSegmentDrag);
  shelf.addEventListener('pointercancel', endSegmentDrag);

  arrange.addEventListener('pointerdown', event => {
    if (event.button !== 0) return;
    const ruler = event.target.closest('.composer-ruler');
    if (ruler) {
      if (playing) stopTransport();
      ui.playhead = Math.max(0, snap((event.clientX - ruler.getBoundingClientRect().left) / ui.zoom, 1)); movePlayhead();
      return;
    }
    const element = event.target.closest('[data-clip]');
    if (!element) return;
    event.preventDefault(); body.focus({ preventScroll: true });
    const clip = project.clips.find(c => c.id === element.dataset.clip);
    drag = { type: 'clip', pointer: event.pointerId, element, clip, x: event.clientX, start: clip.start, trackId: clip.trackId, moved: false };
    arrange.setPointerCapture(event.pointerId);
  });
  arrange.addEventListener('pointermove', event => {
    if (!drag || drag.type !== 'clip' || drag.pointer !== event.pointerId) return;
    if (!drag.moved && Math.abs(event.clientX - drag.x) < 4 && laneAt(event)?.dataset.track === drag.trackId) return;
    drag.moved = true;
    drag.clip.start = Math.max(0, snap(drag.start + (event.clientX - drag.x) / ui.zoom));
    drag.element.style.left = `${drag.clip.start * ui.zoom}px`;
    const lane = laneAt(event);
    if (lane && lane.dataset.track !== drag.clip.trackId) { drag.clip.trackId = lane.dataset.track; lane.append(drag.element); }
  });
  function endClipDrag(event) {
    if (!drag || drag.type !== 'clip' || drag.pointer !== event.pointerId) return;
    const { clip, moved } = drag;
    drag = null;
    if (moved) { ui.selected = { type: 'clip', id: clip.id }; ui.note = -1; render(); } else select('clip', clip.id);
  }
  arrange.addEventListener('pointerup', endClipDrag);
  arrange.addEventListener('pointercancel', endClipDrag);

  render();
  // The piano and the note grid are sized from the card width.
  let benchWidth = bench.clientWidth;
  new ResizeObserver(() => {
    if (drag || held.size || root.hidden || bench.clientWidth === benchWidth || bench.contains(document.activeElement)) return;
    benchWidth = bench.clientWidth; renderBench();
  }).observe(body);
  return {
    show() { root.hidden = false; render(); },
    hide() { silenceAll(); root.hidden = true; },
    load,
  };
}

module.exports = { createComposerViewer };
