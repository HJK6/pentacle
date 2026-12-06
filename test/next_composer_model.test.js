'use strict';

const assert = require('node:assert/strict');
const test = require('node:test');
const model = require('../renderer/next/composer_model');

const near = (actual, expected) => assert.ok(Math.abs(actual - expected) < 1e-9, `${actual} is not ${expected}`);

test('a live take keeps chords and timing in beats and shortens a long pause', () => {
  // 120 bpm: one beat is 500 ms. C4 and E4 overlap, then G4 follows after a four-second pause.
  const notes = model.takeToNotes([
    { pitch: 60, startMs: 1000, durationMs: 500 }, { pitch: 64, startMs: 1250, durationMs: 500 }, { pitch: 67, startMs: 5750, durationMs: 250 },
  ], 120);
  assert.deepEqual(notes.map(n => [n.pitch, n.start, n.length]), [[60, 0, 1], [64, 0.5, 1], [67, 3.5, 0.5]]);
  assert.equal(model.fitLength(notes), 4);
});

test('a built chord starts every picked pitch together for the chosen length and keeps its sound', () => {
  const chord = model.chordSegment([67, 60, 64], 2, { instrument: 'pad', gain: 0.5, fadeIn: 0.5, fadeOut: 1, reverb: 0.4 });
  assert.equal(chord.name, 'C4 · E4 · G4');
  assert.deepEqual(chord.notes.map(n => [n.pitch, n.start, n.length]), [[60, 0, 2], [64, 0, 2], [67, 0, 2]]);
  assert.deepEqual([chord.instrument, chord.length, chord.gain, chord.fadeIn, chord.fadeOut, chord.reverb], ['pad', 2, 0.5, 0.5, 1, 0.4]);
});

test('a clip is an independent copy of its segment', () => {
  const project = model.emptyProject(), source = project.segments[1];
  const clip = model.clipFromSegment(source, project.tracks[0].id, 4);
  clip.notes[0].pitch = 72; clip.gain = 0.2;
  assert.equal(source.notes[0].pitch, 60);
  assert.equal(source.gain, 1);
  assert.notEqual(clip.id, source.id);
  assert.equal(clip.start, 4);
});

test('the schedule turns beats into seconds, applies transpose and trims notes to the clip', () => {
  const project = model.emptyProject();
  project.bpm = 60;
  const [melody, drums] = project.tracks;
  const phrase = model.segment({ name: 'Phrase', notes: [{ pitch: 60, start: 0, length: 1 }, { pitch: 62, start: 1.5, length: 2 }], length: 2, transpose: 12, gain: 0.8, fadeIn: 0.5, fadeOut: 4, reverb: 0.3 });
  project.clips.push(model.clipFromSegment(phrase, melody.id, 2), model.clipFromSegment(project.segments[0], drums.id, 0));
  assert.equal(model.projectLength(project), 4);
  const [clip, beat] = model.schedule(project);
  assert.deepEqual([clip.start, clip.end, clip.gain, clip.reverb, clip.fadeIn, clip.fadeOut], [2, 4, 0.8, 0.3, 0.5, 2]);
  assert.deepEqual(clip.notes.map(n => [n.pitch, n.start, n.length]), [[72, 2, 1], [74, 3.5, 0.5]]);
  assert.equal(beat.kind, 'drums');
  assert.deepEqual(beat.notes.filter(n => n.pitch === 1).map(n => n.start), [1, 3]);

  // Starting at beat 3 drops the first note and leaves the clip half played.
  const [late] = model.schedule(project, 3);
  assert.deepEqual([late.start, late.end], [-1, 1]);
  assert.deepEqual(late.notes.map(n => [n.pitch, n.start, n.length]), [[74, 0.5, 0.5]]);
});

test('fades are linear inside the clip and silent outside it', () => {
  const clip = { start: 2, end: 6, fadeIn: 1, fadeOut: 2 };
  near(model.fadeLevel(clip, 2), 0);
  near(model.fadeLevel(clip, 2.5), 0.5);
  near(model.fadeLevel(clip, 3.5), 1);
  near(model.fadeLevel(clip, 5), 0.5);
  near(model.fadeLevel(clip, 6.5), 0);
  near(model.fadeLevel({ start: 0, end: 1, fadeIn: 0, fadeOut: 0 }, 0), 1);
});

test('mute silences a track and solo silences the others', () => {
  const project = model.emptyProject(), [melody, drums] = project.tracks;
  melody.volume = 0.7;
  assert.equal(model.audibleVolume(project, melody), 0.7);
  melody.mute = true;
  assert.equal(model.audibleVolume(project, melody), 0);
  melody.mute = false; drums.solo = true;
  assert.equal(model.audibleVolume(project, melody), 0);
  assert.equal(model.audibleVolume(project, drums), 1);
});

test('a saved Melody opens as one clip with its holds and rests', () => {
  const project = model.melodyToProject({ id: 'm', name: 'Old tune', defaultGapMs: 250,
    notes: [{ midi: 60, durationMs: 250, gapMs: 0 }, { midi: 62, durationMs: 500, gapMs: 250 }, { midi: 64, durationMs: 250, gapMs: 0 }] });
  assert.equal(project.name, 'Old tune');
  assert.equal(project.bpm, 120);
  assert.equal(project.clips.length, 1);
  assert.deepEqual(project.clips[0].notes.map(n => [n.pitch, n.start, n.length]), [[60, 0, 0.5], [62, 1, 1], [64, 2, 0.5]]);
  const seconds = model.schedule(project)[0].notes.map(n => [n.start, n.length]);
  assert.deepEqual(seconds, [[0, 0.25], [0.5, 0.5], [1, 0.25]]);
});

test('a project survives saving and a damaged one is refused', () => {
  const project = model.emptyProject();
  project.id = 'p1'; project.name = 'Song';
  project.clips.push(model.clipFromSegment(project.segments[0], project.tracks[1].id, 0));
  const reread = JSON.parse(JSON.stringify(project));
  assert.equal(model.validProject(reread), true);
  assert.deepEqual(model.schedule(reread), model.schedule(project));
  assert.equal(model.validProject({ ...reread, name: ' ' }), false);
  assert.equal(model.validProject({ ...reread, clips: [{ ...reread.clips[0], trackId: 'missing' }] }), false);
  assert.equal(model.validProject({ ...reread, segments: [{ ...reread.segments[0], notes: [{ pitch: 9, start: 0, length: 0.25 }] }] }), false);
  assert.equal(model.validProject(null), false);
});

test('splitting a clip cuts held notes and keeps each fade with its end', () => {
  const project = model.emptyProject();
  const phrase = model.segment({ name: 'Phrase', length: 4, fadeIn: 1, fadeOut: 2, echo: 0.5, tone: 0.4, pan: -0.5,
    notes: [{ pitch: 60, start: 0, length: 1 }, { pitch: 62, start: 1.5, length: 1 }, { pitch: 64, start: 3, length: 1 }] });
  const [first, second] = model.splitClip(model.clipFromSegment(phrase, project.tracks[0].id, 8), 2);
  assert.deepEqual([first.start, first.length, first.fadeIn, first.fadeOut], [8, 2, 1, 0]);
  assert.deepEqual(first.notes.map(n => [n.pitch, n.start, n.length]), [[60, 0, 1], [62, 1.5, 0.5]]);
  assert.deepEqual([second.start, second.length, second.fadeIn, second.fadeOut], [10, 2, 0, 2]);
  assert.deepEqual(second.notes.map(n => [n.pitch, n.start, n.length]), [[64, 1, 1]]);
  assert.deepEqual([second.echo, second.tone, second.pan, second.trackId], [0.5, 0.4, -0.5, project.tracks[0].id]);
  assert.notEqual(first.id, second.id);
});
