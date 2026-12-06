'use strict';

const { DRUMS, fadeLevel } = require('./composer_model');

// Each sound is a few oscillators through one envelope. partials: [frequency ratio, level, wave].
// decay falls toward sustain; tail (seconds) lets a held note die away like a struck string.
const SOUNDS = {
  piano: { partials: [[1, 0.72, 'sine'], [2, 0.18, 'sine'], [3, 0.07, 'sine'], [4, 0.03, 'sine']], attack: 0.008, decay: 0.05, sustain: 0.6, tail: 2.5, release: 0.05 },
  lead: { partials: [[1, 0.42, 'sawtooth'], [1.006, 0.3, 'sawtooth']], filter: 2600, attack: 0.012, decay: 0.08, sustain: 0.8, release: 0.1 },
  pad: { partials: [[1, 0.36, 'sawtooth'], [0.996, 0.3, 'sawtooth'], [2.004, 0.12, 'triangle']], filter: 1500, attack: 0.22, decay: 0.2, sustain: 0.85, release: 0.5 },
  bass: { partials: [[0.5, 0.8, 'triangle'], [0.5, 0.2, 'square']], filter: 800, attack: 0.006, decay: 0.08, sustain: 0.75, release: 0.08 },
  pluck: { partials: [[1, 0.7, 'triangle'], [2, 0.2, 'sine']], attack: 0.003, decay: 0.03, sustain: 0.7, tail: 0.3, release: 0.06 },
  organ: { partials: [[1, 0.5, 'sine'], [2, 0.28, 'sine'], [3, 0.14, 'sine'], [4, 0.08, 'sine']], attack: 0.012, decay: 0.01, sustain: 1, release: 0.05 },
};
const LEVEL = 0.3;

function createAudio() {
  let ctx = null, master = null, room = null, noise = null, run = null, live = null;

  function context() {
    if (!ctx) {
      ctx = new (window.AudioContext || window.webkitAudioContext)();
      const limiter = ctx.createDynamicsCompressor();
      master = ctx.createGain(); master.gain.value = 0.9;
      master.connect(limiter); limiter.connect(ctx.destination);
      live = ctx.createGain(); live.connect(master);
      // A decaying noise burst stands in for a recorded room.
      const seconds = 2.2, impulse = ctx.createBuffer(2, ctx.sampleRate * seconds, ctx.sampleRate);
      for (let channel = 0; channel < 2; channel++) {
        const data = impulse.getChannelData(channel);
        for (let i = 0; i < data.length; i++) data[i] = (Math.random() * 2 - 1) * (1 - i / data.length) ** 2.4;
      }
      room = ctx.createConvolver(); room.buffer = impulse; room.connect(master);
      noise = ctx.createBuffer(1, ctx.sampleRate, ctx.sampleRate);
      const samples = noise.getChannelData(0);
      for (let i = 0; i < samples.length; i++) samples[i] = Math.random() * 2 - 1;
    }
    if (ctx.state === 'suspended') ctx.resume();
    return ctx;
  }

  // A sustained voice. Without an end it sounds until released.
  function voice(destination, instrument, midi, start, end, velocity = 1) {
    const sound = SOUNDS[instrument] || SOUNDS.piano, peak = LEVEL * velocity;
    const gain = ctx.createGain();
    let output = gain;
    if (sound.filter) { output = ctx.createBiquadFilter(); output.type = 'lowpass'; output.frequency.value = sound.filter; gain.connect(output); }
    output.connect(destination);
    const frequency = 440 * 2 ** ((midi - 69) / 12);
    const oscillators = sound.partials.map(([ratio, level, type]) => {
      const osc = ctx.createOscillator(), partial = ctx.createGain();
      osc.type = type; osc.frequency.value = frequency * ratio; partial.gain.value = level;
      osc.connect(partial); partial.connect(gain); osc.start(start);
      return osc;
    });
    gain.gain.setValueAtTime(0, start);
    gain.gain.linearRampToValueAtTime(peak, start + sound.attack);
    gain.gain.setTargetAtTime(peak * sound.sustain, start + sound.attack, sound.decay);
    if (sound.tail) gain.gain.setTargetAtTime(0.0001, start + sound.attack + sound.decay * 3, sound.tail);
    const v = { output, oscillators, ended: false,
      release(time) {
        if (v.ended) return;
        v.ended = true;
        // Releasing inside the attack would cancel the ramp and leave the note silent.
        const t = Math.max(ctx.currentTime, time, start + sound.attack + 0.005);
        gain.gain.cancelScheduledValues(t);
        gain.gain.setTargetAtTime(0, t, sound.release / 3);
        oscillators.forEach(o => { try { o.stop(t + sound.release * 2 + 0.05); } catch (_) {} });
      },
      silence() {
        try { output.disconnect(); } catch (_) {}
        oscillators.forEach(o => { try { o.stop(); } catch (_) {} });
      } };
    if (end != null) v.release(end);
    return v;
  }

  function burst(destination, start, seconds, level, filterType, frequency, q = 0.7) {
    const source = ctx.createBufferSource(), filter = ctx.createBiquadFilter(), gain = ctx.createGain();
    source.buffer = noise; source.loop = true;
    filter.type = filterType; filter.frequency.value = frequency; filter.Q.value = q;
    gain.gain.setValueAtTime(level, start); gain.gain.exponentialRampToValueAtTime(0.001, start + seconds);
    source.connect(filter); filter.connect(gain); gain.connect(destination);
    source.start(start); source.stop(start + seconds + 0.02);
    return source;
  }
  function sweep(destination, start, seconds, level, from, to, type = 'sine') {
    const osc = ctx.createOscillator(), gain = ctx.createGain();
    osc.type = type; osc.frequency.setValueAtTime(from, start); osc.frequency.exponentialRampToValueAtTime(to, start + seconds * 0.6);
    gain.gain.setValueAtTime(level, start); gain.gain.exponentialRampToValueAtTime(0.001, start + seconds);
    osc.connect(gain); gain.connect(destination); osc.start(start); osc.stop(start + seconds + 0.02);
    return osc;
  }
  function drum(destination, index, start, velocity = 1) {
    const id = DRUMS[index]?.id, v = velocity;
    if (id === 'kick') return [sweep(destination, start, 0.35, v, 150, 45)];
    if (id === 'snare') return [burst(destination, start, 0.18, 0.6 * v, 'highpass', 1200), sweep(destination, start, 0.12, 0.45 * v, 190, 120, 'triangle')];
    if (id === 'hat') return [burst(destination, start, 0.05, 0.32 * v, 'highpass', 7000)];
    if (id === 'open') return [burst(destination, start, 0.3, 0.28 * v, 'highpass', 6500)];
    if (id === 'clap') return [0, 0.012, 0.024].map(delay => burst(destination, start + delay, delay === 0.024 ? 0.16 : 0.02, 0.5 * v, 'bandpass', 1300, 1.2));
    if (id === 'tom') return [sweep(destination, start, 0.3, 0.8 * v, 180, 90)];
    return [];
  }

  function stop() {
    if (!run) return;
    const ended = run; run = null;
    clearTimeout(ended.timer);
    try { ended.dry.disconnect(); ended.wet.disconnect(); } catch (_) {}
    ended.sources.forEach(source => { if (source.silence) source.silence(); else { try { source.stop(); } catch (_) {} } });
  }

  return {
    // Live playing: hold until noteOff, or pass seconds for a fixed length.
    noteOn(instrument, midi, seconds = null) {
      const c = context();
      return voice(live, instrument, midi, c.currentTime, seconds == null ? null : c.currentTime + seconds);
    },
    noteOff(v) { if (v && ctx) v.release(ctx.currentTime); },
    hit(index) { const c = context(); drum(live, index, c.currentTime); },
    // Cut everything played by hand, including fixed-length notes still to run.
    silenceLive() {
      if (!ctx) return;
      live.disconnect(); live = ctx.createGain(); live.connect(master);
    },
    // clips come from model.schedule(): times in seconds from now.
    play(clips, seconds, onEnd) {
      stop();
      const c = context(), begin = c.currentTime + 0.05;
      const dry = c.createGain(), wet = c.createGain(), tracks = new Map(), sources = [];
      dry.connect(master); wet.connect(room);
      for (const clip of clips) {
        // Each track has a direct and a reverb gain, so its volume, mute and solo govern both.
        if (!tracks.has(clip.trackId)) {
          const direct = c.createGain(), echo = c.createGain();
          direct.gain.value = echo.gain.value = clip.volume; direct.connect(dry); echo.connect(wet);
          tracks.set(clip.trackId, [direct, echo]);
        }
        const bus = c.createGain(), send = c.createGain(), [direct, echo] = tracks.get(clip.trackId);
        // Clip effects in order: brightness, left/right, then repeats that feed back and fade.
        let shaped = bus;
        if (clip.tone < 1) { const filter = c.createBiquadFilter(); filter.type = 'lowpass'; filter.frequency.value = 250 * 2 ** (clip.tone * 6.3); shaped.connect(filter); shaped = filter; }
        if (clip.pan) { const panner = c.createStereoPanner(); panner.pan.value = clip.pan; shaped.connect(panner); shaped = panner; }
        if (clip.echo > 0) {
          const delay = c.createDelay(2), feedback = c.createGain(), level = c.createGain();
          delay.delayTime.value = Math.min(2, clip.echoTime); feedback.gain.value = 0.2 + clip.echo * 0.4; level.gain.value = clip.echo;
          shaped.connect(delay); delay.connect(feedback); feedback.connect(delay); delay.connect(level); level.connect(direct);
        }
        shaped.connect(direct); shaped.connect(send); send.connect(echo); send.gain.value = clip.reverb;
        // The gain follows model.fadeLevel: when the fades overlap they meet at a peak below full volume.
        const start = begin + clip.start, end = begin + clip.end, opening = Math.max(begin, start);
        const span = clip.end - clip.start, fades = clip.fadeIn + clip.fadeOut, overlap = fades > span;
        const peak = overlap ? clip.gain * span / fades : clip.gain, risen = start + (overlap ? clip.fadeIn * span / fades : clip.fadeIn);
        bus.gain.setValueAtTime(clip.gain * fadeLevel(clip, Math.max(0, clip.start)), opening);
        if (clip.fadeIn > 0 && risen > opening) bus.gain.linearRampToValueAtTime(peak, risen);
        if (clip.fadeOut > 0) {
          const falling = overlap ? risen : end - clip.fadeOut;
          if (falling > opening) bus.gain.setValueAtTime(peak, falling);
          bus.gain.linearRampToValueAtTime(0, end);
        }
        for (const note of clip.notes) {
          if (clip.kind === 'drums') sources.push(...drum(bus, note.pitch, begin + note.start, note.velocity));
          else sources.push(voice(bus, clip.instrument, note.pitch, begin + note.start, begin + note.start + note.length, note.velocity));
        }
      }
      const current = run = { dry, wet, tracks, sources, begin, timer: setTimeout(() => {
        if (run !== current) return;
        // Let release tails finish before the nodes go.
        run = null; setTimeout(() => { try { dry.disconnect(); wet.disconnect(); } catch (_) {} }, 1500);
        onEnd?.();
      }, (seconds + 0.05) * 1000) };
    },
    stop,
    // Seconds since the running playback began, or null.
    position: () => run && ctx ? Math.max(0, ctx.currentTime - run.begin) : null,
    setTrackVolume(trackId, volume) { run?.tracks.get(trackId)?.forEach(g => g.gain.setTargetAtTime(volume, ctx.currentTime, 0.01)); },
    state: () => ctx?.state ?? 'idle',
  };
}

module.exports = { createAudio, SOUNDS };
