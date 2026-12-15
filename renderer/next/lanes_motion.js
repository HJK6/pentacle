'use strict';

// Movement between the screens of the lanes card, as on the phone (`LanesStack.tsx`): screens are a stack. Opening a
// lane, goal or item scales the screen underneath up toward the pressed point and brings the new one in from small;
// going back reverses it. A pressed lane's mark flies to the head of its page. All of it stays inside the card, under
// its head, and with reduced motion screens replace each other at once.

const PUSH_MS = 430;
const POP_MS = 340;
const FLY_MS = 460;
const UNDER_SCALE = 1.55;
const OVER_SCALE = 0.8;
const UNDER_GONE = 0.65;
const OVER_WHOLE = 0.6;

const clamp = (value, lo = 0, hi = 1) => Math.max(lo, Math.min(hi, value));
const mix = (a, b, t) => a + (b - a) * t;

/** cubic-bezier(x1, y1, x2, y2) as a function of time, by bisection on x. */
function bezier(x1, y1, x2, y2) {
  const at = (a, b, t) => 3 * a * (1 - t) * (1 - t) * t + 3 * b * (1 - t) * t * t + t * t * t;
  return x => {
    if (x <= 0) return 0;
    if (x >= 1) return 1;
    let lo = 0, hi = 1, t = x;
    for (let i = 0; i < 24; i++) {
      t = (lo + hi) / 2;
      if (at(x1, x2, t) < x) lo = t; else hi = t;
    }
    return at(y1, y2, t);
  };
}
const ease = bezier(0.2, 0.8, 0.2, 1);

/** The poses of the two screens of a transition at progress p (0 to 1, eased). `under` is the screen beneath the other. */
function stackPoses(kind, p) {
  if (kind === 'push') {
    return {
      under: { scale: mix(1, UNDER_SCALE, p), opacity: 1 - clamp(p / UNDER_GONE) },
      over: { scale: mix(OVER_SCALE, 1, p), opacity: clamp(p / OVER_WHOLE) },
    };
  }
  const q = 1 - p;
  return {
    under: { scale: mix(1, UNDER_SCALE, q), opacity: 1 - clamp(q / UNDER_GONE) },
    over: { scale: mix(OVER_SCALE, 1, q), opacity: clamp(q / OVER_WHOLE) },
  };
}

function createStackMotion({ doc, reduced = () => false, schedule = fn => globalThis.requestAnimationFrame(fn), stamp = () => globalThis.performance.now(), onDone = () => {} } = {}) {
  let running = null;

  function settle() {
    if (!running) return;
    const current = running;
    running = null;
    current.token += 1;
    current.finish();
  }

  /**
   * Run one transition. `incoming` is the new screen, already a child of `root` in place of the old one; `outgoing` is
   * the screen it replaces, detached. `push` brings `incoming` in over `outgoing`; `pop` takes `outgoing` away from
   * over `incoming`. `point` is where the press was, relative to the card.
   */
  function run({ root, kind, incoming, outgoing, point, mark, outgoingTop = 0 }) {
    settle();
    if (reduced() || !incoming || !outgoing || !root.contains(incoming)) { if (mark && mark.target) mark.target.style.visibility = ''; return null; }
    const ms = kind === 'push' ? PUSH_MS : POP_MS;
    const stack = doc.createElement('div');
    stack.className = 'next-lanes-stack';
    stack.dataset.testid = 'next-lanes-stack';
    stack.dataset.motion = kind;
    stack.dataset.ms = String(ms);
    // Moving a screen into the stack resets its scroll; both are put back where they were.
    const incomingTop = incoming.scrollTop || 0;
    root.insertBefore(stack, incoming);
    const under = kind === 'push' ? outgoing : incoming;
    const over = kind === 'push' ? incoming : outgoing;
    stack.append(under, over);
    for (const screen of [incoming, outgoing]) { screen.classList.add('next-lanes-screen'); screen.style.pointerEvents = 'none'; }
    // Only once the screens are laid out in the stack can they hold an offset.
    incoming.scrollTop = incomingTop;
    outgoing.scrollTop = outgoingTop;
    under.dataset.screen = 'under';
    over.dataset.screen = 'over';
    const origin = point ? `${point.x}px ${point.y}px` : '50% 50%';
    under.style.transformOrigin = origin;
    over.style.transformOrigin = origin;
    const pose = (screen, value) => { screen.style.transform = `scale(${value.scale})`; screen.style.opacity = String(value.opacity); };
    const apply = p => { const poses = stackPoses(kind, p); pose(under, poses.under); pose(over, poses.over); };
    const flight = mark && mark.source && mark.target ? flyMark(mark) : null;
    const state = {
      token: 0,
      stack,
      finish() {
        const top = incoming.scrollTop;
        for (const screen of [incoming, outgoing]) { screen.classList.remove('next-lanes-screen'); screen.style.cssText = ''; delete screen.dataset.screen; }
        if (outgoing.parentNode) outgoing.remove();
        if (stack.parentNode) { stack.parentNode.insertBefore(incoming, stack); stack.remove(); }
        incoming.scrollTop = top;
        if (flight) flight.finish();
        root.dataset.motion = '';
        onDone();
      },
    };
    running = state;
    root.dataset.motion = kind;
    apply(0);
    const t0 = stamp(), mine = state.token;
    const step = at => {
      if (running !== state || mine !== state.token) return;
      const t = clamp((at - t0) / ms);
      if (t >= 1) { settle(); return; }
      apply(ease(t));
      schedule(step);
    };
    schedule(step);
    if (flight) flight.start();
    return state;
  }

  /** A pressed lane's mark flies from where it was to the head of its page, arriving at 34. */
  function flyMark({ source, target, root }) {
    const card = target.ownerDocument;
    const from = source.getBoundingClientRect(), to = target.getBoundingClientRect();
    const clone = source.cloneNode(true);
    clone.classList.add('next-lanes-flying');
    clone.dataset.testid = 'next-lanes-flying-mark';
    clone.dataset.ms = String(FLY_MS);
    clone.style.cssText = `position:fixed;left:${from.left}px;top:${from.top}px;width:${from.width}px;height:${from.height}px;margin:0;z-index:20;pointer-events:none;transform-origin:0 0`;
    card.body.appendChild(clone);
    target.style.visibility = 'hidden';
    const scale = to.width && from.width ? to.width / from.width : 1;
    let done = false;
    const flight = {
      clone,
      finish() {
        if (done) return;
        done = true;
        clone.remove();
        target.style.visibility = '';
      },
      start() {
        const t0 = stamp();
        const step = at => {
          if (done) return;
          const raw = clamp((at - t0) / FLY_MS);
          if (raw >= 1) { flight.finish(); return; }
          const t = ease(raw);
          clone.style.transform = `translate(${(to.left - from.left) * t}px,${(to.top - from.top) * t}px) scale(${mix(1, scale, t)})`;
          schedule(step);
        };
        schedule(step);
      },
    };
    return flight;
  }

  return { run, settle, get running() { return running; } };
}

module.exports = { FLY_MS, POP_MS, PUSH_MS, UNDER_GONE, OVER_WHOLE, bezier, createStackMotion, ease, stackPoses };
