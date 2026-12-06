'use strict';

// Composer data model. Positions and lengths are beats; the project tempo turns them into time.
// A segment is a reusable phrase on the shelf; a clip is an independent copy placed on a track.

const NAMES = ['C', 'C♯', 'D', 'D♯', 'E', 'F', 'F♯', 'G', 'G♯', 'A', 'A♯', 'B'];
const INSTRUMENTS = [
  { id: 'piano', name: 'Piano' }, { id: 'lead', name: 'Synth lead' }, { id: 'pad', name: 'Pad' },
  { id: 'bass', name: 'Bass' }, { id: 'pluck', name: 'Pluck' }, { id: 'organ', name: 'Organ' },
];
// A drum note's pitch is its index here.
const DRUMS = [
  { id: 'kick', name: 'Kick' }, { id: 'snare', name: 'Snare' }, { id: 'hat', name: 'Hat' },
  { id: 'open', name: 'Open hat' }, { id: 'clap', name: 'Clap' }, { id: 'tom', name: 'Tom' },
];
const MIN_PITCH = 24, MAX_PITCH = 96, STEP = 0.25, MELODY_BPM = 120;

const pitchName = midi => `${NAMES[((midi % 12) + 12) % 12]}${Math.floor(midi / 12) - 1}`;
const isBlack = midi => [1, 3, 6, 8, 10].includes(((midi % 12) + 12) % 12);
const snap = (value, step = STEP) => Math.round(value / step) * step;
const clamp = (value, min, max) => Math.min(max, Math.max(min, value));
const newId = () => globalThis.crypto?.randomUUID?.() || `${Date.now()}-${Math.random().toString(36).slice(2)}`;
const copyNotes = notes => notes.map(({ pitch, start, length, velocity = 1 }) => ({ pitch, start, length, velocity }));
const notesEnd = notes => notes.reduce((end, note) => Math.max(end, note.start + note.length), 0);
const fitLength = (notes, minimum = 1) => Math.max(minimum, Math.ceil(notesEnd(notes) - 1e-9));

function segment({ name, kind = 'notes', instrument = 'piano', notes = [], length, gain = 1, fadeIn = 0, fadeOut = 0, reverb = 0, echo = 0, tone = 1, pan = 0, transpose = 0 }) {
  const copied = copyNotes(notes);
  return { id: newId(), name, kind, instrument, notes: copied, length: length ?? fitLength(copied), gain, fadeIn, fadeOut, reverb, echo, tone, pan, transpose };
}

// Silences longer than maxGap beats shrink to maxGap, so a pause to think does not stretch the take.
function compressSilence(notes, maxGap) {
  const sorted = copyNotes(notes).sort((a, b) => a.start - b.start);
  let end = 0, shift = 0;
  for (const note of sorted) {
    const start = note.start - shift;
    if (start - end > maxGap) { shift += start - end - maxGap; note.start = end + maxGap; } else note.start = start;
    end = Math.max(end, note.start + note.length);
  }
  return sorted;
}

// Live events are measured in milliseconds from the first press.
function takeToNotes(events, bpm, maxGap = 2) {
  const beat = 60000 / bpm;
  const first = events.reduce((min, e) => Math.min(min, e.startMs), Infinity);
  return compressSilence(events.map(e => ({
    pitch: e.pitch, start: (e.startMs - first) / beat, length: Math.max(0.05, e.durationMs / beat), velocity: e.velocity ?? 1,
  })), maxGap).map(note => ({ ...note, start: Math.round(note.start * 1000) / 1000, length: Math.round(note.length * 1000) / 1000 }));
}

function chordSegment(pitches, length, settings = {}) {
  const sorted = [...pitches].sort((a, b) => a - b);
  return segment({ ...settings, name: sorted.map(pitchName).join(' · '), length, notes: sorted.map(pitch => ({ pitch, start: 0, length })) });
}

function defaultBeat() {
  const hit = (pitch, ...starts) => starts.map(start => ({ pitch, start, length: STEP }));
  return segment({ name: 'Basic beat', kind: 'drums', instrument: 'drums', length: 4,
    notes: [...hit(0, 0, 2, 2.5), ...hit(1, 1, 3), ...hit(2, 0, 0.5, 1, 1.5, 2, 2.5, 3, 3.5)] });
}

function clipFromSegment(source, trackId, start) {
  return { ...segment(source), trackId, start: Math.max(0, start) };
}

// Cut a clip in two at a beat inside it, so each part can carry its own sound. A note held across
// the cut ends there. The fade in stays with the first part and the fade out with the second.
function splitClip(clip, at) {
  const first = clipFromSegment({ ...clip, length: at, fadeOut: 0, fadeIn: Math.min(clip.fadeIn, at),
    notes: clip.notes.filter(note => note.start < at).map(note => ({ ...note, length: Math.min(note.length, at - note.start) })) }, clip.trackId, clip.start);
  const second = clipFromSegment({ ...clip, length: clip.length - at, fadeIn: 0, fadeOut: Math.min(clip.fadeOut, clip.length - at),
    notes: clip.notes.filter(note => note.start >= at).map(note => ({ ...note, start: note.start - at })) }, clip.trackId, clip.start + at);
  return [first, second];
}

const track = name => ({ id: newId(), name, volume: 1, mute: false, solo: false });

function emptyProject() {
  return { id: null, name: '', bpm: 120, tracks: [track('Melody'), track('Drums')], clips: [],
    segments: [defaultBeat(), chordSegment([60, 64, 67], 2)] };
}

const projectLength = project => project.clips.reduce((end, clip) => Math.max(end, clip.start + clip.length), 0);
const trackEnd = (project, trackId) => project.clips.reduce((end, clip) => clip.trackId === trackId ? Math.max(end, clip.start + clip.length) : end, 0);

// A muted track, or any other track while one is soloed, plays at zero volume.
function audibleVolume(project, t) {
  return t.mute || (!t.solo && project.tracks.some(other => other.solo)) ? 0 : t.volume;
}

// Flatten the clips into seconds relative to fromBeat. Clip times can be negative when playback
// starts inside a clip; notes that already ended are dropped. Silent tracks stay scheduled so
// they can be unmuted while playing.
function schedule(project, fromBeat = 0) {
  const beat = 60 / project.bpm;
  const result = [];
  for (const t of project.tracks) {
    for (const clip of project.clips) {
      if (clip.trackId !== t.id || clip.start + clip.length <= fromBeat) continue;
      const notes = clip.notes
        .filter(note => note.start < clip.length && clip.start + note.start + note.length > fromBeat)
        .map(note => {
          const start = Math.max(clip.start + note.start, fromBeat), end = Math.min(clip.start + note.start + note.length, clip.start + clip.length);
          return { pitch: clip.kind === 'drums' ? note.pitch : clamp(note.pitch + clip.transpose, 0, 127), start: (start - fromBeat) * beat, length: (end - start) * beat, velocity: note.velocity ?? 1 };
        });
      result.push({ trackId: t.id, volume: audibleVolume(project, t), kind: clip.kind, instrument: clip.instrument, gain: clip.gain, reverb: clip.reverb, echo: clip.echo, echoTime: 0.75 * beat, tone: clip.tone, pan: clip.pan,
        start: (clip.start - fromBeat) * beat, end: (clip.start + clip.length - fromBeat) * beat,
        fadeIn: Math.min(clip.fadeIn, clip.length) * beat, fadeOut: Math.min(clip.fadeOut, clip.length) * beat, notes });
    }
  }
  return result;
}

// Clip gain at a time inside it, as a fraction of its volume: the fades are linear.
function fadeLevel(clip, time) {
  if (time < clip.start || time > clip.end) return 0;
  const rise = clip.fadeIn > 0 ? Math.min(1, (time - clip.start) / clip.fadeIn) : 1;
  const fall = clip.fadeOut > 0 ? Math.min(1, (clip.end - time) / clip.fadeOut) : 1;
  return Math.min(rise, fall);
}

// A saved Melody is one voice: each note has a hold and the rest before it, in milliseconds.
function melodyToSegment(score) {
  const beat = 60000 / MELODY_BPM;
  let at = 0;
  const notes = score.notes.map((note, index) => {
    if (index) at += note.gapMs;
    const start = at; at += note.durationMs;
    return { pitch: note.midi, start: start / beat, length: note.durationMs / beat };
  });
  return segment({ name: score.name, notes });
}

function melodyToProject(score) {
  const project = emptyProject(), imported = melodyToSegment(score);
  project.name = score.name; project.bpm = MELODY_BPM;
  project.segments.unshift(imported);
  project.clips.push(clipFromSegment(imported, project.tracks[0].id, 0));
  return project;
}

const finite = (value, min, max) => Number.isFinite(value) && value >= min && value <= max;
const validNote = (note, kind) => note && Number.isInteger(note.pitch) && (kind === 'drums' ? finite(note.pitch, 0, DRUMS.length - 1) : finite(note.pitch, 0, 127))
  && finite(note.start, 0, 1e5) && finite(note.length, 0.001, 1e5);
const validSegment = s => s && typeof s.id === 'string' && typeof s.name === 'string' && (s.kind === 'notes' || s.kind === 'drums')
  && typeof s.instrument === 'string' && finite(s.length, 0.25, 1e5) && finite(s.gain, 0, 2) && finite(s.fadeIn, 0, 1e5) && finite(s.fadeOut, 0, 1e5)
  && finite(s.reverb, 0, 1) && finite(s.echo, 0, 1) && finite(s.tone, 0, 1) && finite(s.pan, -1, 1) && finite(s.transpose, -48, 48) && Array.isArray(s.notes) && s.notes.every(note => validNote(note, s.kind));
function validProject(p) {
  return !!p && typeof p.id === 'string' && !!p.id && typeof p.name === 'string' && !!p.name.trim() && finite(p.bpm, 30, 300)
    && Array.isArray(p.tracks) && p.tracks.length > 0 && p.tracks.every(t => t && typeof t.id === 'string' && typeof t.name === 'string' && finite(t.volume, 0, 2))
    && Array.isArray(p.segments) && p.segments.every(validSegment)
    && Array.isArray(p.clips) && p.clips.every(c => validSegment(c) && finite(c.start, 0, 1e5) && p.tracks.some(t => t.id === c.trackId));
}

module.exports = { INSTRUMENTS, DRUMS, MIN_PITCH, MAX_PITCH, STEP, pitchName, isBlack, snap, clamp, newId, copyNotes, notesEnd, fitLength,
  segment, compressSilence, takeToNotes, chordSegment, defaultBeat, clipFromSegment, splitClip, track, emptyProject, projectLength, trackEnd,
  audibleVolume, schedule, fadeLevel, melodyToSegment, melodyToProject, validProject };
