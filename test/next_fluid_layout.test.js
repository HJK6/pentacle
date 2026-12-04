'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const layout = require('../renderer/next/layout');
const W = 1440;
const fresh = (width = W, rail) => layout.shut(layout.createLayoutState(width, rail), 'lanes', width);
const open = (state, id, width = W) => layout.show(state, 'chat', id, width);
const dash = (state, width = W) => layout.show(state, 'dash', 'melody', width);
const last = layout.markUsed;
const seats = (state, width = W) => layout.visibleSeats?.(state, width) ??
  [...(layout.fits(state, width).assistant ? ['assistant'] : []), ...layout.fits(state, width).cards];
const start = () => open(fresh(), 'a');

test('U1 chat admission uses the active pane, not the newest or a fixed slot', () => {
  const one = start();
  const two = open(one, 'b');
  assert.deepEqual(seats(two), ['chat', 'chat2'], 'the second admission occupies a second visible pane');
  assert.equal(two.chat, 'a');
  assert.equal(two.chat2, 'b');
  let s = open(two, 'a');
  assert.equal(s.last, 'chat');
  assert.equal(s.chat2, 'b');
  s = open(s, 'c'); assert.equal(s.chat2, 'c'); assert.equal(s.chat, 'a');
  s = open(s, 'd'); assert.equal(s.chat, 'd'); assert.equal(s.chat2, 'c');
  s = open(s, '__new__'); assert.equal(s.chat2, '__new__');
  s = open(s, '__new__'); assert.equal(s.chat, 'd');
  s = layout.replaceChat(s, 'chat2', 'created'); assert.equal(s.chat2, 'created');
  assert.equal(open(layout.toggleFullScreen(two, 'chat', W), 'a').solo, 'chat', 'the reference does not move an already-visible chat');
  assert.equal(open(layout.toggleFullScreen(two, 'chat2', W), 'c').solo, null);
  assert.equal(open(last(one, 'assistant'), 'b').chat, 'b');
  assert.deepEqual(seats(open(last(one, 'assistant'), 'b')), ['assistant', 'chat']);
  assert.deepEqual(seats(open(last(dash(one), 'chat'), 'b')), ['chat', 'chat2']);
  assert.equal(open(dash(one), 'b').dash, 'melody');
  assert.deepEqual(seats(open(dash(fresh()), 'a')), ['chat', 'dash']);
  assert.deepEqual(seats(open(last(dash(fresh()), 'assistant'), 'a')), ['assistant', 'chat']);
  const showDash = dash(two);
  assert.equal(showDash.chat, null); assert.equal(showDash.chat2, 'b');
  assert.deepEqual(seats(showDash), ['chat2', 'dash']);
  const linked = layout.follow(two, 'chat2', 'design:example', W);
  assert.equal(linked.chat, null); assert.equal(linked.chat2, 'b');
  assert.deepEqual(seats(linked), ['chat2', 'dash']);
  assert.deepEqual(seats(layout.shut(two, 'chat', W)), ['assistant', 'chat2']);
  assert.deepEqual(seats(layout.shut(two, 'chat2', W)), ['assistant', 'chat']);
  assert.deepEqual(seats(layout.shut(open(layout.toAssistant(one, W), 'b'), 'chat2', W)), ['chat']);
});

test('U2 mark toggles actual stage/overlay, preserves sessions and remembers use', () => {
  const one = start();
  const aside = layout.toAssistant(last(one, 'assistant'), W);
  assert.deepEqual(seats(aside), ['chat'], 'mark hides Assistant, not the open chat');
  assert.equal(aside.last, 'chat');
  const back = layout.toAssistant(aside, W);
  assert.deepEqual(seats(back), ['assistant', 'chat']); assert.equal(back.last, 'assistant');
  assert.deepEqual(seats(layout.toAssistant(fresh(), W)), []);
  assert.deepEqual(seats(layout.toAssistant(layout.toAssistant(fresh(), W), W)), ['assistant']);
  assert.deepEqual(seats(layout.shut(aside, 'chat', W)), ['assistant']);
  const two = open(one, 'b');
  for (const s of [two, dash(one), layout.toggleFullScreen(one, 'chat', W)]) {
    const out = layout.toAssistant(s, W);
    assert.equal(out.overlay, true);
    assert.deepEqual(seats(out), seats(s));
    assert.equal(last(out, 'assistant').last, s.last);
    assert.equal(layout.dismissAssistant(out).overlay, false);
    assert.equal(layout.toAssistant(out, W).overlay, false);
  }
  const kept = layout.keepAssistant(layout.toAssistant(two, W), W);
  assert.equal(kept.chat, null); assert.equal(kept.chat2, 'b');
  const dashKept = layout.keepAssistant(layout.toAssistant(dash(one), W), W);
  assert.equal(dashKept.chat, 'a'); assert.deepEqual(seats(dashKept), ['assistant','dash']);
  assert.equal(layout.keepAssistant(layout.toAssistant(layout.toggleFullScreen(one,'chat',W), W), W).solo, null);
  const underlying = dash(one);
  const afterSolo = layout.keepAssistant(layout.toAssistant(layout.toggleFullScreen(underlying, 'dash', W), W), W);
  assert.deepEqual(seats(afterSolo), seats(underlying), 'Keep only leaves solo when a pair is already behind it');
  const narrow = layout.toAssistant(open(fresh(640), 'a', 640), 640);
  assert.equal(narrow.overlay, true);
  const keptNarrow = layout.keepAssistant(narrow, 640);
  assert.deepEqual(layout.visibleSeats(keptNarrow, 640), ['assistant'],
    'Keep actually puts Assistant on the narrow stage');
  assert.equal(keptNarrow.overlay, false);
  assert.equal(keptNarrow.chat, null);
  assert.equal(narrow.chat, 'a', 'Keep does not mutate the input state');
  assert.equal(layout.toAssistant(layout.toAssistant(open(fresh(640, 'top'), 'a', 640), 640), 640).overlay, false);
  const explicit = layout.toAssistant(open(fresh(), 'a'), W);
  const covered = layout.toAssistant(open(explicit, 'b'), W);
  const link = layout.follow(covered, 'assistant', 'design:example', W);
  assert.equal(link.aside, true, 'following from the overlay must not toggle the mark');
  assert.equal(link.overlay, true);
  assert.equal(layout.fits(link, W).assistant, false);
  const phone = layout.toAssistant(open(fresh(440), 'a', 440), 440);
  assert.deepEqual(seats(phone, 440), ['assistant']); assert.equal(phone.chat, null);
});

function geometry(state, key, start) {
  const order = seats(state);
  const sizes = Object.fromEntries(order.map(k => [k, 400]));
  const boxes = Object.fromEntries(order.map((k, i) => [k, { left: 60 + i * 412 }]));
  return { order, sizes, boxes, key, start, bounds: { left: 60, top: 0, edge: W } };
}

test('U3 drag crosses the neighbour midpoint with hysteresis and changes only visible seat order', () => {
  const s = start();
  const d = geometry(s, 'chat', { x: 530, y: 46 });
  // On the base, a pointer journey cannot change the projected order.
  const hold = layout.aimDrag?.(d, 310, 46) ?? d;
  const swap = layout.aimDrag?.(d, 309, 46) ?? d;
  assert.deepEqual(hold.order, ['assistant', 'chat']);
  assert.deepEqual(swap.order, ['chat', 'assistant'], 'left edge must pass midpoint minus eight');
  const back = layout.aimDrag(swap, 530, 46);
  assert.deepEqual(back.order, d.order);
  assert.deepEqual(layout.aimDrag(d, 530, 146).order, d.order);
  const moved = layout.dropSection(s, swap, W);
  assert.deepEqual(seats(moved), ['chat', 'assistant']);
  assert.deepEqual(moved.seats.slice(2), ['chat2','dash','lanes']);
  assert.deepEqual(seats(s), ['assistant','chat'], 'Escape discards the uncommitted drag');
  assert.equal(layout.liftReached(3, 3), false); assert.equal(layout.liftReached(3, 4), true);
});

test('U4 taken-there edges and top, with lane fixed and proportions retained', () => {
  const s = start();
  const d = geometry(s, 'chat', { x: 1399, y: 50 });
  const aim = (g, x, y) => layout.aimDrag?.(g, x, y) ?? { ...g, type: 'slot' };
  assert.equal(aim(d, 1417, 55).type, 'right', 'a deliberate move into right strip takes a half');
  assert.equal(aim(d, 1410, 55).type, 'slot');
  const leftStart = {...d, start: {x: 96, y: 50}};
  assert.equal(aim(leftStart, 90, 50).type, 'slot');
  assert.equal(aim(leftStart, 79, 50).type, 'left');
  const topStart = { ...d, start: {x: 530, y: 24}};
  assert.equal(aim(topStart, 530, 17).type, 'slot');
  assert.equal(aim(topStart, 530, 13).type, 'full');
  assert.equal(aim(d, 75, 15).type, 'full');
  assert.equal(aim({ ...d, key: 'assistant' }, 75, 15).type, 'full');
  assert.equal(layout.dropSection(s, aim(d, 75, 15), W).solo, 'chat');
  const half = layout.dropSection(s, aim(d, 1417, 55), W);
  assert.equal(half.half, 'chat');
  assert.deepEqual(layout.seatWidths(half, ['assistant','chat'], 1368), {assistant: 684, chat: 672});
  const withLanes = layout.show(s, 'lanes', true, W);
  const lane = geometry(withLanes, 'lanes', {x: 950, y: 50});
  const moved = layout.dropSection(withLanes, aim(lane, 75, 15), W);
  assert.equal(seats(moved)[0], 'lanes');
  assert.equal(layout.seatWidths(moved, seats(moved), 1368).lanes, 344);
  const hold = {...half, shares: { assistant: 350, dash: 500 }};
  const sized = layout.seatWidths(hold, ['assistant','chat','dash'], 1800);
  assert.ok(Math.abs(sized.assistant / sized.dash - .7) < 1e-6);
});

test('U5 measured widths persist as shares and reset; no lane boundary', () => {
  const s = start(); const keys = ['assistant','chat'];
  // The legacy grip retains pixels instead of scaling at a different width.
  const sized = layout.resizeBoundary?.({...s, half: 'chat'}, keys, {assistant: 500, chat: 500}, 0, -50) ??
    layout.setAssistantWidth(s, 450, 1012, W);
  const widths = layout.seatWidths?.(sized, keys, 2012) ?? { assistant: sized.assistantWidth };
  assert.equal(widths.assistant, 900, 'a 45% drag survives doubling the movable width');
  assert.equal(sized.half, null);
  const floor = layout.resizeBoundary(s, keys, {assistant: 500, chat: 500}, 0, 900);
  assert.deepEqual(floor.shares, {assistant: 688, chat: 312});
  assert.equal(layout.resizeBoundary(s, keys, {assistant: 500, chat: 500}, 0, -900).shares.assistant, 280);
  assert.equal(layout.resizeBoundary(s, ['assistant','lanes'], {assistant: 500, lanes: 344}, 0, 80), s);
  assert.deepEqual(layout.resetWidths(sized).shares, {});
  assert.equal(layout.resetWidths({...sized, half:'chat'}).half, null);
});

test('U6 stored Top changes room; absent and unknown default to Left', () => {
  const show = rail => seats(open(fresh(640, rail), 'a', 640), 640);
  assert.deepEqual(show('top'), ['assistant','chat'], 'stored Top changes the fit at this exact width');
  assert.deepEqual(show(undefined), ['chat']);
  assert.deepEqual(show('right'), ['chat']);
  assert.equal(layout.setRail(fresh(), 'top').rail, 'top');
  assert.equal(layout.setRail(fresh(640, 'top'), 'typo').rail, 'left');
});

test('Assistant can take full screen beside an open chat and return', () => {
  const initial = start();
  const solo = layout.toggleFullScreen(initial, 'assistant', W);
  assert.equal(solo.solo, 'assistant');
  assert.deepEqual(layout.fits(solo, W).cards, []);
  assert.equal(layout.fits(solo, W).assistant, true);
  const restored = layout.toggleFullScreen(solo, 'assistant', W);
  assert.equal(restored.solo, null);
  assert.deepEqual(seats(restored), ['assistant', 'chat']);
});

test('carrying Assistant onto either half displaces only the chosen chat', () => {
  const two = open(start(), 'b');
  for (const [side, removed] of [['left','chat'], ['right','chat2']]) {
    const result = layout.seatAssistant(two, side, W);
    assert.equal(result[removed], null);
    assert.equal(layout.fits(result, W).assistant, true);
    const main = seats(result).filter(key => key !== 'lanes');
    assert.equal(main[side === 'left' ? 0 : main.length - 1], 'assistant');
  }
});

test('Assistant full screen preserves cards, lanes and exit routes', () => {
  const withChat = layout.show(start(), 'lanes', true, W);
  const solo = layout.toggleFullScreen(withChat, 'assistant', W);
  assert.deepEqual(seats(solo), ['assistant']);
  assert.equal(layout.show(solo, 'lanes', true, W).solo, null);
  assert.equal(layout.show(solo, 'dash', 'melody', W).solo, null);
  assert.equal(layout.show(solo, 'chat', 'a', W).solo, null);
  const aside = layout.toAssistant(solo, W);
  assert.equal(aside.solo, null); assert.equal(aside.aside, true);
  assert.equal(layout.toAssistant(aside, W).solo, null);
  const followed = layout.follow(solo, 'assistant', 'melody', W);
  assert.equal(followed.solo, null);
  assert.equal(layout.shut(followed, 'dash', W).solo, null);
  assert.equal(layout.shut(solo, 'chat', W).solo, null);
  assert.equal(layout.toggleFullScreen(fresh(), 'assistant', W).solo, null);
  assert.equal(layout.toggleFullScreen(withChat, 'assistant', 440).solo, null);
  assert.equal(layout.fits(solo, 440).solo, undefined);
  assert.equal(layout.fits(solo, W).assistant, true);
});

test('Assistant carry preserves a linked chat or closes the targeted dashboard', () => {
  const linked = layout.follow(start(), 'chat', 'melody', W);
  const main = seats(linked).filter(key => key !== 'lanes');
  const chatSide = main[0] === 'chat' ? 'left' : 'right';
  const dashSide = chatSide === 'left' ? 'right' : 'left';
  const overChat = layout.seatAssistant(linked, chatSide, W);
  assert.equal(overChat.chat, 'a'); assert.equal(overChat.dash, 'melody');
  assert.ok(seats(layout.shut(overChat, 'dash', W)).includes('chat'));
  const overDash = layout.seatAssistant(linked, dashSide, W);
  assert.equal(overDash.chat, 'a'); assert.equal(overDash.dash, null); assert.equal(overDash.peek, null);
  const narrow = layout.toAssistant(open(fresh(610), 'a', 610), 610);
  const noFit = layout.seatAssistant(narrow, 'left', 610);
  assert.equal(noFit.chat, 'a'); assert.equal(noFit.overlay, true);
  const solo = layout.toggleFullScreen(start(), 'chat', W);
  assert.equal(layout.seatAssistant(solo, 'right', W).solo, null);
  const linkedSolo=layout.follow(solo,'chat','melody',W);
  const mainSolo=seats(linkedSolo).filter(key=>key!=='lanes');
  for (const target of ['chat','dash']) {
    const side=mainSolo[0]===target?'left':'right';
    const placed=layout.seatAssistant(linkedSolo,side,W);
    const after=target==='chat'?layout.shut(placed,'dash',W):placed;
    assert.equal(after.solo,null); assert.ok(seats(after).includes('assistant')); assert.ok(seats(after).includes('chat'));
  }
});

test('Assistant half width is clamped to leave the other pane its minimum', () => {
  const width=682; const initial=open(fresh(width),'a',width);
  const aside=layout.toAssistant(initial,width);
  const seated=layout.seatAssistant(aside,'left',width);
  assert.equal(layout.fits(seated,width).assistant,true);
  assert.deepEqual(layout.seatWidths(seated,layout.visibleSeats(seated,width),610),{assistant:286,chat:312});
  const withLanes=layout.show(start(),'lanes',true,W);
  const placed=layout.seatAssistant(layout.toAssistant(withLanes,W),'right',W);
  const size=layout.seatWidths(placed,layout.visibleSeats(placed,W),1368);
  assert.equal(size.assistant,684);assert.equal(size.lanes,344);
});

test('a picture that must stand alone brings Assistant out without displacing it', () => {
  const width=900;const initial=layout.follow(open(fresh(width),'a',width),'assistant','picture:test',width);
  const result=layout.seatAssistant(initial,'left',width);
  assert.equal(result.dash,'picture:test');assert.equal(result.chat,initial.chat);
  assert.equal(result.overlay,true);assert.deepEqual(result.seats,initial.seats);
});

test('a picture link leaves Assistant full screen and stands alone on a narrow stage', () => {
  const width=900;const withChat=open(fresh(width),'a',width);
  const full=layout.toggleFullScreen(withChat,'assistant',width);
  assert.equal(full.solo,'assistant');
  const followed=layout.follow(full,'assistant','picture:test',width);
  assert.equal(followed.solo,null);assert.deepEqual(seats(followed,width),['dash']);
  const closed=layout.shut(followed,'dash',width);assert.equal(closed.solo,null);
  assert.ok(seats(closed,width).includes('assistant'));
  const dashboard=layout.show(fresh(),'dash','melody',W);
  assert.equal(layout.shut(layout.toggleFullScreen(dashboard,'assistant',W),'dash',W).solo,null);
});

test('both carry sides work from full screen, one chat, empty stage and a wide picture', () => {
  for (const side of ['left','right']) {
    const one=start(); const aside=layout.toAssistant(one,W); const returned=layout.seatAssistant(aside,side,W);
    assert.equal(returned.chat,'a');assert.equal(returned.last,'assistant');assert.ok(seats(returned).includes('assistant'));
    const empty=layout.toAssistant(fresh(),W);const alone=layout.seatAssistant(empty,side,W);
    assert.deepEqual(seats(alone),['assistant']);
    const two=open(one,'b'); const solo=layout.toggleFullScreen(two,'chat',W);
    const placed=layout.seatAssistant(solo,side,W);assert.equal(placed.solo,null);assert.equal(seats(placed).filter(k=>k==='chat'||k==='chat2').length,1);
    const linked=layout.follow(one,'chat','picture:test',W); const before=seats(linked).filter(k=>k!=='lanes');
    const expectedTarget=side==='left'?before[0]:before.at(-1);const after=layout.seatAssistant(linked,side,W);
    if(expectedTarget==='dash'){assert.equal(after.dash,null);assert.equal(after.chat,'a');}
    else {assert.equal(after.dash,'picture:test');assert.equal(after.chat,'a');assert.ok(seats(layout.shut(after,'dash',W)).includes('chat'));}
    assert.ok(seats(after).includes('assistant'));
  }
});
