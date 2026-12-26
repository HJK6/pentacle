'use strict';

// The web gate scenario for typed question cards (spec_pentacle__web_question_card_types_2026_12): the twelve fixture
// cards delivered as notification frames, drawn in the Questions card, screenshotted and answered once each. Then the
// routine card's own words and the pictures that open large, wide and at phone width, dark and light.

const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');

const FIXTURE = path.join(__dirname, '..', '..', '..', 'services', 'chat-stream-v2', 'tests', 'fixtures', 'typed_cards_v1.json');
// A 4 by 3 PNG for every blob, so pictures draw without a blob store.
const PICTURE = 'iVBORw0KGgoAAAANSUhEUgAAAAQAAAADCAIAAAA7ljmRAAAAFElEQVR4nGP8z8Dwn4EIwESMolGFxAEAj6gDDVQ1A2gAAAAASUVORK5CYII=';

function seeded(card) {
  let counter = 0;
  return JSON.parse(JSON.stringify(card).replace(/0{64}/g, () => String((counter++ % 9) + 1).repeat(64)));
}

function notification(card) {
  if (card.card.design) card.card.design.current = true;
  return {
    notification_id: `typed-notice-${card.id}`, producer: 'agent_question.v1', state: 'open', severity: 'info', title: card.title, body: card.body,
    created_at: new Date(Date.now() - 5 * 60000).toISOString(), actions: [{ kind: 'yes_no' }],
    question: {
      question_id: `typed-${card.id}`, producer_stream_id: 'local:web-gate-1', response_mode: card.response_mode, options: card.options,
      state: 'open', answer: null, snoozed_until: null, spec_id: null, allow_custom: true, card: card.card,
    },
  };
}

// What each fixture card sends for its natural answer: how to give it, and the resolve arguments.
const NATURAL = {
  spend: { send: true, args: { selections: ['approve'], submit: true } },
  send: { send: true, args: { selections: ['full'], submit: true } },
  limit: { send: true, args: { selections: ['raise_90'], submit: true } },
  permission: { send: true, args: { selections: ['read_once'], submit: true } },
  routine: { click: '.next-question-option', send: true, args: { selections: ['start'], submit: true } },
  decision: { send: true, args: { selections: ['auto'], submit: true } },
  'decision-pictures': { send: true, args: { selections: ['steps'], submit: true } },
  action: { click: '.next-question-option', send: true, args: { selections: ['done'], submit: true } },
  'action-code': { type: ['.nq-input', 'CODE-1'], send: true, args: { custom_text: 'CODE-1', submit: true } },
  input: { type: ['.nq-input', '8'], send: true, args: { text: '8 mm', submit: true } },
  check: { click: '.next-question-option', send: true, args: { selections: ['yes'], submit: true } },
  review: { click: '.nq-approve', args: { selections: ['approve'], submit: true } },
};

// Nothing in the Lanes seat reaches past its right edge, and the seat does not scroll sideways.
const SEAT_FITS = `(() => {
  const seat = document.querySelector('.lanes-card');
  if (!seat || seat.hidden) return { fits: false, reason: 'no seat' };
  const edge = seat.getBoundingClientRect().right + 1;
  const wide = [...seat.querySelectorAll('*')].filter(node => { const box = node.getBoundingClientRect(); return box.width > 0 && box.right > edge; })
    .slice(0, 6).map(node => node.className || node.tagName);
  const scrollers = [...seat.querySelectorAll('*')].filter(node => node.scrollWidth > node.clientWidth + 1 && getComputedStyle(node).overflowX !== 'visible'
    && !/ellipsis/.test(getComputedStyle(node).textOverflow)).slice(0, 6).map(node => node.className || node.tagName);
  return { fits: !wide.length && !scrollers.length, wide, scrollers };
})()`;

const OWN_WORDS = 'Change the plate first';
const FOOTER = `(() => {
  const main = document.querySelector('.nq-footer-main');
  return { buttons: [...main.children].map(node => node.textContent),
    choices: [...document.querySelectorAll('.nq-form .next-question-option')].map(node => node.dataset.optionValue),
    disabled: main.querySelector('.next-question-send').disabled };
})()`;
// What a picture opened and closed again must leave as it was.
const PAGE_BEHIND = `(() => ({
  question: document.querySelector('.nq-page')?.dataset.questionId || null,
  words: document.querySelector('.nq-form > .next-question-own')?.value ?? null,
  chosen: [...document.querySelectorAll('.nq-form .is-selected')].map(node => node.dataset.optionValue),
  hidden: [...document.querySelectorAll('.card, .pane')].map(node => node.hidden),
  scrolled: [...document.querySelectorAll('.lanes-card, .lanes-card *')].map(node => node.scrollTop).filter(Boolean),
}))()`;
const VIEWER = `(() => {
  const dialog = document.querySelector('dialog.slot-chat-image-viewer');
  const picture = dialog.querySelector('img').getBoundingClientRect();
  const close = dialog.querySelector('button').getBoundingClientRect();
  return { modal: dialog.matches(':modal'), covers: dialog.contains(document.elementFromPoint(4, innerHeight / 2)),
    onClose: document.activeElement === dialog.querySelector('button'),
    fits: picture.width > 0 && picture.left >= 0 && picture.right <= innerWidth && picture.top >= close.bottom && picture.bottom <= innerHeight,
    box: [picture.left, picture.top, picture.width, picture.height].map(Math.round), window: [innerWidth, innerHeight] };
})()`;

async function cardWordsAndPictures(ctx, wait, shot) {
  const { session, report } = ctx;
  const settle = () => session.eval('new Promise(resolve => setTimeout(resolve, 250))');
  const key = async (name, code) => {
    for (const type of ['keyDown', 'keyUp']) await session.send('Input.dispatchKeyEvent', { type, key: name, code: name, windowsVirtualKeyCode: code });
  };
  // New blob ids, so these cards' pictures are read again, and read large enough that they have to be fitted.
  let blob = 0;
  const fresh = JSON.parse(fs.readFileSync(FIXTURE, 'utf8')).cards.filter(card => ['routine', 'decision-pictures'].includes(card.id))
    .map(card => JSON.parse(JSON.stringify(card).replace(/0{64}/g, () => 'abcdef'[blob++ % 6].repeat(64))));
  await session.eval(`(() => {
    const canvas = Object.assign(document.createElement('canvas'), { width: 2400, height: 1600 });
    const pen = canvas.getContext('2d');
    pen.fillStyle = '#2b5c8a'; pen.fillRect(0, 0, 2400, 1600);
    pen.strokeStyle = '#ffffff'; pen.lineWidth = 40; pen.strokeRect(20, 20, 2360, 1560);
    pen.beginPath(); pen.moveTo(0, 0); pen.lineTo(2400, 1600); pen.stroke();
    const large = canvas.toDataURL('image/png').split(',')[1];
    window.cc.chatFetchBlob = async () => ({ ok: true, content_b64: large });
    return true;
  })()`);

  const open = async id => {
    if (await session.eval("!!document.querySelector('.nq-back')")) await session.click('.nq-back');
    if (!await session.eval("!document.querySelector('.lanes-card').hidden && !document.querySelector('.questions-face').hidden")) await session.click('.rail-button[aria-label^="Questions"]');
    await wait(`!!document.querySelector('.nq-row[data-question-id="${id}"]')`, `${id} listed`);
    await session.click(`.nq-row[data-question-id="${id}"]`);
    await wait(`document.querySelector('.nq-page')?.dataset.questionId === '${id}' && !!document.querySelector('.nq-form')`, `${id} drawn`);
  };

  // Opened twice: once closed by the real Escape key, once by the close button.
  const opensLarge = async (selector, name, tag) => {
    await wait(`!!document.querySelector('${selector} img')`, `${tag}: ${name} picture drawn`);
    await session.eval(`document.querySelector('${selector}').scrollIntoView({ block: 'center' }); true`);
    await settle();
    const before = await session.eval(PAGE_BEHIND);
    for (const way of ['escape', 'button']) {
      await session.click(selector);
      await wait("!!document.querySelector('dialog.slot-chat-image-viewer[open] img')?.naturalWidth", `${tag}: ${name} picture open`);
      await settle();
      const view = await session.eval(VIEWER);
      report.ok(`${tag}: the ${name} picture opens modal, fitted under its close button`, view.modal && view.covers && view.onClose && view.fits, view);
      // Once, a real pointer press on the picture first: the focus and the Escape after it must stay in the viewer.
      const pressed = way === 'escape' && name === 'block' && tag === '1440-dark';
      if (way === 'escape') {
        await shot(`next-typed-picture-${name}-${tag}-open.png`);
        if (pressed) {
          const [left, top, wide, high] = view.box;
          for (const type of ['mousePressed', 'mouseReleased']) {
            await session.send('Input.dispatchMouseEvent', { type, x: left + wide / 2, y: top + high / 2, button: 'left', clickCount: 1 });
          }
          report.ok(`${tag}: after a press on the large picture, the focus is still in the viewer`,
            await session.eval("document.activeElement === document.querySelector('.slot-chat-image-viewer-close')"));
          await session.eval(`window.__pageKeys = []; window.__pageKey = event => window.__pageKeys.push(event.key);
            document.addEventListener('keydown', window.__pageKey); true`);
        }
        await key('Escape', 27);
      } else await session.click('.slot-chat-image-viewer-close');
      await wait("!document.querySelector('dialog.slot-chat-image-viewer')", `${tag}: ${name} picture closed by ${way}`);
      await settle();
      if (pressed) {
        const reached = await session.eval("document.removeEventListener('keydown', window.__pageKey); window.__pageKeys");
        report.ok(`${tag}: the Escape after the press never reaches the page`, reached.length === 0, reached);
      }
      report.ok(`${tag}: after ${way}, focus is back on the ${name} picture`, await session.eval(`document.activeElement === document.querySelector('${selector}')`));
      const after = await session.eval(PAGE_BEHIND);
      report.ok(`${tag}: after ${way}, the page behind the ${name} picture is as it was`, JSON.stringify(after) === JSON.stringify(before), { before, after });
      await shot(`next-typed-picture-${name}-${tag}-closed-${way}.png`);
    }
  };

  for (const width of [1440, 440]) {
    for (const theme of ['dark', 'light']) {
      const tag = `${width}-${theme}`;
      await session.send('Emulation.setDeviceMetricsOverride', { width, height: width === 440 ? 956 : 900, deviceScaleFactor: 1, mobile: false });
      await wait(`window.innerWidth === ${width}`, `${tag}: the window`);
      await session.eval(`document.documentElement.dataset.theme = '${theme}'; window.__fixtureAnswers.length = 0; true`);
      const [routine, pictures] = ['routine', 'decision-pictures'].map(id => fresh.find(card => card.id === id))
        .map(card => notification({ ...card, id: `${card.id}-${tag}` }));
      await session.eval(`(() => {
        for (const notice of ${JSON.stringify([routine, pictures])}) window.__fixtureSocket.dispatchEvent(new MessageEvent('message', { data: JSON.stringify({ event: 'chat-stream:frame', args: [{ type: 'notification', notification: notice }], fixture: true }) }));
        return true;
      })()`);

      await open(routine.question.question_id);
      const field = "document.querySelector('.nq-form > .next-question-own')";
      const typeWords = async () => {
        await session.eval(`${field}.focus(); true`);
        await session.send('Input.insertText', { text: OWN_WORDS });
      };
      let footer = await session.eval(FOOTER);
      report.ok(`${tag}: routine offers two choices and waits for an answer`,
        footer.choices.join('|') === 'start|refuse' && footer.disabled && await session.eval(`${field}.value === ''`), footer);
      await shot(`next-typed-own-${tag}-empty.png`);
      await typeWords();
      footer = await session.eval(FOOTER);
      report.ok(`${tag}: words enable Send and keep the choices available`,
        footer.buttons.join('|') === 'Skip|Send answer' && !footer.disabled && footer.choices.length === 2, footer);
      await shot(`next-typed-own-${tag}-typed.png`);
      await session.eval(`${field}.select(); true`);
      await key('Backspace', 8);
      footer = await session.eval(FOOTER);
      report.ok(`${tag}: clearing the field sends nothing and disables Send`, footer.disabled && footer.choices.length === 2, footer);
      await shot(`next-typed-own-${tag}-cleared.png`);
      const withChoice = theme === 'light';
      if (withChoice) await session.click('.next-question-option[data-option-value="start"]');
      await typeWords();
      assert.equal(await session.eval("document.querySelectorAll('.nq-form .next-question-option.is-selected').length"), withChoice ? 1 : 0);
      await opensLarge('.nq-pic', 'block', tag);
      await session.click('.next-question-send');
      await wait('window.__fixtureAnswers.length === 1', `${tag}: the words are sent`);
      await settle();
      const sent = await session.eval('window.__fixtureAnswers');
      assert.equal(sent.length, 1);
      assert.equal(sent[0][0], routine.notification_id);
      assert.deepEqual(sent[0][2], { ...(withChoice ? { selections: ['start'] } : {}), custom_text: OWN_WORDS, submit: true }, `${tag} own words`);
      report.ok(`${tag}: Send includes exactly the typed words and any explicit selection`, true, sent[0][2]);
      await wait("!!document.querySelector('.next-question-sent-label')", `${tag}: receipt`);
      await shot(`next-typed-own-${tag}-sent.png`);

      await open(pictures.question.question_id);
      await session.click('.nq-tile[data-option-value="steps"]');
      await typeWords();
      await opensLarge('.nq-big-pic', 'larger', tag);
      await session.click('.next-question-send');
      await wait('window.__fixtureAnswers.length === 2', `${tag}: picture option and note sent`);
      const pictureAnswer = await session.eval('window.__fixtureAnswers[1]');
      assert.equal(pictureAnswer[0], pictures.notification_id);
      assert.deepEqual(pictureAnswer[2], { selections: ['steps'], custom_text: OWN_WORDS, submit: true });
      await wait("!!document.querySelector('.next-question-sent-label')", `${tag}: picture receipt`);
    }
  }
  await session.eval("document.documentElement.dataset.theme = 'dark'; true");
}

async function typedQuestions(ctx) {
  const { session, report } = ctx;
  const cards = JSON.parse(fs.readFileSync(FIXTURE, 'utf8')).cards.map(seeded);
  const notices = cards.map(notification);
  const wait = (expression, label) => session.waitFor(expression, { timeoutMs: ctx.timeoutMs, label });
  const shot = name => session.screenshot(path.join(report.dir, name));
  const capture = await session.send('Page.addScriptToEvaluateOnNewDocument', { source: `(() => { const Native=window.WebSocket; window.WebSocket=class extends Native { constructor(...args) { super(...args); window.__fixtureSocket=this; } }; })()` });
  const { visit } = require('./next_scenarios');
  try {
    await visit(ctx, 1440);
    await session.eval(`(() => {
      window.__fixtureAnswers = [];
      window.cc.notificationResolve = async (...args) => { window.__fixtureAnswers.push(args); return { ok: true }; };
      window.cc.chatFetchBlob = async () => ({ ok: true, content_b64: ${JSON.stringify(PICTURE)} });
      window.cc.promptList = async () => ({ ok: true, questions: [] });
      window.__fixtureSnoozes = [];
      window.cc.promptSnooze = async args => { window.__fixtureSnoozes.push(args); return { ok: true }; };
      window.cc.notificationList = async args => ({ ok: true, notifications: ${JSON.stringify(notices)}.filter(item => (args?.notification_ids || []).includes(item.notification_id)) });
      const emit = frame => window.__fixtureSocket.dispatchEvent(new MessageEvent('message', { data: JSON.stringify({ event: 'chat-stream:frame', args: [frame], fixture: true }) }));
      for (const notice of ${JSON.stringify(notices)}) emit({ type: 'notification', notification: notice });
      return true;
    })()`);
    await wait(`document.querySelector('.rail-button[aria-label^="Questions"]')?.dataset.count === '${cards.length}'`, 'the rail counts the twelve questions');
    // A seat that is already open on Lanes takes the question mark in place.
    await session.click('.rail-button[aria-label^="Questions"]');
    await wait("!!document.querySelector('.questions-face:not([hidden]) .nq-row')", 'the Questions card lists the questions');
    report.ok('the question mark opens Questions in the Lanes seat and no popover', await session.eval(`!document.querySelector('.questions-popover') && document.querySelectorAll('.nq-row').length === ${cards.length} && document.querySelector('.nq-count').textContent === '${cards.length} waiting'`));
    await shot('next-typed-list.png');

    for (const card of cards) {
      const natural = NATURAL[card.id];
      await session.click(`.nq-row[data-question-id="typed-${card.id}"]`);
      await wait(`document.querySelector('.nq-form')?.dataset.kind === '${card.card.kind}' && document.querySelector('.nq-title')?.textContent === ${JSON.stringify(card.title)}`, `${card.id} card drawn`);
      await session.eval('new Promise(resolve => setTimeout(resolve, 250))');
      await shot(`next-typed-${card.id}.png`);
      report.ok(`${card.id}: kind line, title and the parts of its card`, await session.eval(`document.querySelector('.nq-kind').textContent.startsWith(${JSON.stringify(card.card.kind.toUpperCase())}) && document.documentElement.scrollWidth <= document.documentElement.clientWidth`));
      const seat = await session.eval(SEAT_FITS);
      report.ok(`${card.id}: the card fits the seat with no sideways overflow`, seat.fits, seat);
      if (natural.type) await session.eval(`(() => { const field = document.querySelector(${JSON.stringify(natural.type[0])}); field.value = ${JSON.stringify(natural.type[1])}; field.dispatchEvent(new Event('input', { bubbles: true })); return true; })()`);
      if (natural.click) await session.click(natural.click);
      if (natural.send) await session.click('.next-question-send');
      await wait(`window.__fixtureAnswers.length === ${cards.indexOf(card) + 1}`, `${card.id} answered`);
      const sent = await session.eval('window.__fixtureAnswers.at(-1)');
      assert.equal(sent[0], `typed-notice-${card.id}`);
      assert.deepEqual(sent[2], natural.args, `${card.id} arguments`);
      report.ok(`${card.id}: exactly one answer leaves with its arguments`, true, sent[2]);
      await wait("!!document.querySelector('.next-question-sent-label')", `${card.id} receipt`);
      if (card.id === 'spend') await shot('next-typed-spend-sent.png');
      if (await session.eval("!!document.querySelector('.nq-back')")) await session.click('.nq-back');
      await wait("document.querySelector('.nq-card-title')?.textContent === 'Questions'", 'back to the list');
    }

    // The spend card in each theme, and the list and the spend card at phone width without sideways overflow.
    await session.eval(`(() => {
      window.__fixtureAnswers.length = 0;
      const emit = frame => window.__fixtureSocket.dispatchEvent(new MessageEvent('message', { data: JSON.stringify({ event: 'chat-stream:frame', args: [{ ...frame, notification: { ...frame.notification, notification_id: frame.notification.notification_id + '-again', question: { ...frame.notification.question, question_id: frame.notification.question.question_id + '-again' } } }], fixture: true }) }));
      for (const notice of ${JSON.stringify(notices)}) emit({ type: 'notification', notification: notice });
      return true;
    })()`);
    await wait("document.querySelectorAll('.nq-row').length === 12", 'the questions are asked again for the theme shots');
    // The review card's feedback box (review-feedback); recording itself is covered in jsdom.
    await session.click('.nq-row[data-question-id="typed-review-again"]');
    await wait("!!document.querySelector('.nq-shot')", 'the review card again');
    await session.eval("[...document.querySelectorAll('.nq-footer-main button')].find(button => button.textContent === 'Give feedback').click(); true");
    await wait("!document.querySelector('.nq-feedback').hidden", 'the feedback box opens');
    report.ok('feedback: the box, Cancel and a disabled Send feedback replace the footer', await session.eval("document.querySelector('.nq-feedback-send').disabled && !!document.querySelector('.nq-feedback-cancel') && document.querySelector('.nq-footer-main').closest('[hidden]') !== null"));
    await shot('next-typed-review-feedback.png');
    await session.click('.nq-feedback-cancel');
    // The review beside Design at 1440 (review-design): both cards show.
    await session.click('.nq-shot');
    await wait("!document.querySelector('.design-card')?.hidden && !document.querySelector('.lanes-card').hidden", 'Design opens beside the card');
    await session.eval('new Promise(resolve => setTimeout(resolve, 400))');
    await shot('next-typed-review-design.png');
    // The gate's Design has no board with the fixture's ids, so it does not report showing that board and
    // stays open when the question is left; the close on leaving is proven in jsdom.
    await session.click('.nq-back');
    await wait("document.querySelector('.nq-card-title')?.textContent === 'Questions'", 'back to the list from the review');
    if (await session.eval("!document.querySelector('.design-card').hidden")) await session.click('.design-card [aria-label="Close"]');
    await wait("document.querySelector('.design-card').hidden", 'Design closed');
    // An action card sent to Later (action-later): the list moves on and holds it under Later, and it can be brought back.
    await session.click('.nq-row[data-question-id="typed-action-again"]');
    await wait("!!document.querySelector('.nq-later')", 'the action card with its Later row');
    await session.eval("[...document.querySelectorAll('.nq-later .nq-chip')].find(chip => chip.textContent === 'In 1 hour').click(); true");
    await wait("window.__fixtureSnoozes.length === 1 && document.querySelector('.nq-page')?.dataset.questionId !== 'typed-action-again'", 'the card moves on after Later');
    if (await session.eval("!!document.querySelector('.nq-back')")) await session.click('.nq-back');
    await wait("/^Later · 1$/.test(document.querySelector('.nq-fold')?.textContent || '')", 'the list holds the action card under Later');
    report.ok('action-later: the chip snoozes with nothing else sent, and the list shows it under Later', await session.eval("window.__fixtureAnswers.length === 0 && Object.keys(window.__fixtureSnoozes[0]).sort().join() === 'question_id,until'"));
    await shot('next-typed-action-later.png');
    await session.click('.nq-row.is-later[data-question-id="typed-action-again"]');
    await wait("[...document.querySelectorAll('.nq-footer-later button')].some(button => button.textContent === 'Bring back now')", 'Bring back now on the card from Later');
    await session.eval("[...document.querySelectorAll('.nq-footer-later button')].find(button => button.textContent === 'Bring back now').click(); true");
    await wait("window.__fixtureSnoozes.length === 2 && window.__fixtureSnoozes[1].until === null", 'Bring back now snoozes to now');
    if (await session.eval("!!document.querySelector('.nq-back')")) await session.click('.nq-back');
    await wait("document.querySelector('.nq-card-title')?.textContent === 'Questions'", 'back to the list');
    // The Lanes face in the same seat (lane); the typed card inside a lane is proven in jsdom.
    await session.click('.rail-button[aria-label^="Atlas"]');
    await wait("!!document.querySelector('.lanes-card:not([hidden])') && document.querySelector('.questions-face').hidden", 'Lanes replaces Questions in the seat');
    await shot('next-typed-lane.png');
    await session.click('.rail-button[aria-label^="Questions"]');
    await wait("document.querySelector('.nq-card-title')?.textContent === 'Questions'", 'Questions comes back on its list');
    await session.click('.nq-row[data-question-id="typed-spend-again"]');
    await wait("document.querySelector('.nq-form')?.dataset.subkind === 'spend'", 'the spend card again');
    for (const theme of ['light', 'cosmic', 'dark']) {
      await session.eval(`document.documentElement.dataset.theme = ${JSON.stringify(theme)}; true`);
      await shot(`next-typed-spend-${theme}.png`);
    }
    await session.click('.nq-back');
    for (const theme of ['light', 'cosmic', 'dark']) {
      await session.eval(`document.documentElement.dataset.theme = ${JSON.stringify(theme)}; true`);
      await shot(`next-typed-list-${theme}.png`);
    }
    await session.send('Emulation.setDeviceMetricsOverride', { width: 440, height: 956, deviceScaleFactor: 1, mobile: false });
    await wait('window.innerWidth === 440', 'phone width');
    // The layout settles after the resize; the check is about where it settles.
    await session.waitFor('document.documentElement.scrollWidth <= document.documentElement.clientWidth', { timeoutMs: 3000 }).catch(() => {});
    const overflow = await session.eval(`(() => { const width = document.documentElement.clientWidth; return { width, scroll: document.documentElement.scrollWidth,
      wide: [...document.querySelectorAll('body *')].filter(node => node.getBoundingClientRect().right > width + 1).slice(0, 6).map(node => node.className || node.tagName) }; })()`);
    report.ok('the list fits at 440 wide', overflow.scroll <= overflow.width, overflow);
    await shot('next-typed-list-440.png');
    await session.click('.nq-row[data-question-id="typed-spend-again"]');
    await wait("document.querySelector('.nq-form')?.dataset.subkind === 'spend'", 'the spend card at phone width');
    const narrow = await session.eval(`(() => ({ scroll: document.documentElement.scrollWidth, width: document.documentElement.clientWidth, seat: ${SEAT_FITS} }))()`);
    report.ok('the spend card fits at 440 wide', narrow.scroll <= narrow.width && narrow.seat.fits, narrow);
    await shot('next-typed-spend-440.png');
    await session.click('.nq-back');
    await wait("document.querySelector('.nq-card-title')?.textContent === 'Questions'", 'back to the list at phone width');
    report.ok('the Questions card takes the stage under 600 px', await session.eval("!!document.querySelector('.questions-face:not([hidden])') && document.querySelector('.pane').hidden"));

    // Under 600 px one card shows: the picture opens Design in place of the card, and closing Design returns to the same
    // question on the same screen.
    await session.click('.nq-row[data-question-id="typed-review-again"]');
    await wait("!!document.querySelector('.nq-shot')", 'the review card at phone width');
    await session.click('[aria-label="Next screen"]');
    const where = await session.eval("document.querySelector('.nq-nav-where').textContent");
    await session.click('.nq-shot');
    await wait("!document.querySelector('.design-card').hidden && document.querySelector('.lanes-card').hidden", 'Design replaces the card under 600 px');
    await shot('next-typed-review-design-440.png');
    await session.click('.design-card [aria-label="Close"]');
    await wait("document.querySelector('.design-card').hidden", 'Design closes');
    await session.eval('new Promise(resolve => setTimeout(resolve, 400))');
    const back = await session.eval(`(() => ({ lanesHidden: document.querySelector('.lanes-card').hidden, faceHidden: document.querySelector('.questions-face').hidden,
      page: document.querySelector('.nq-page')?.dataset.questionId || null, title: document.querySelector('.nq-card-title')?.textContent || null,
      shot: !!document.querySelector('.nq-shot'), where: document.querySelector('.nq-nav-where')?.textContent || null }))()`);
    report.ok('closing Design returns to the same review question on the same screen',
      !back.lanesHidden && !back.faceHidden && back.page === 'typed-review-again' && back.shot && back.where === where, { where, back });

    await cardWordsAndPictures(ctx, wait, shot);
  } finally { await session.send('Page.removeScriptToEvaluateOnNewDocument', { identifier: capture.identifier }); }
}

module.exports = { typedQuestions };

// The real journey on the gate's daemon: a spend card and an action card asked through the daemon's own `prompt.ask`
// (the contract's validator and delivery), answered in the browser, and read back with `prompt.list`.
async function typedQuestionsDaemon(ctx, ownedIds, hooks) {
  const H = require('./next_lanes_harness');
  const { session, report } = ctx;
  const cards = JSON.parse(fs.readFileSync(FIXTURE, 'utf8')).cards.map(seeded);
  const spend = cards.find(card => card.id === 'spend');
  const action = cards.find(card => card.id === 'action');
  const asked = {};
  for (const card of [spend, action]) {
    asked[card.id] = await H.seedQuestion(ctx, ownedIds, { key: `typed-${card.id}`, title: card.title, body: card.body, options: card.options, card: card.card });
  }
  report.ok('the daemon accepts and keeps both typed cards', !!asked.spend.envelope?.card && !!asked.action.envelope?.card, { kinds: [asked.spend.envelope?.card?.kind, asked.action.envelope?.card?.kind] });
  hooks.push(await H.enterNext(ctx, 1440));
  const wait = (expression, label) => session.waitFor(expression, { timeoutMs: ctx.timeoutMs, label });
  const rowFor = card => `.nq-row[data-question-id="${asked[card.id].question_id}"]`;
  await session.click('.rail-button[aria-label^="Questions"]');
  await wait(`!!document.querySelector(${JSON.stringify(rowFor(spend))}) && !!document.querySelector(${JSON.stringify(rowFor(action))})`, 'both typed questions are listed');
  await session.click(rowFor(spend));
  await wait("document.querySelector('.nq-form')?.dataset.subkind === 'spend'", 'spend card drawn');
  report.ok('the daemon-delivered spend card shows its recommended answer selected', await session.eval("document.querySelector('.next-question-option.is-selected')?.textContent.includes('RECOMMENDED')"));
  await session.eval("window.__sawReceipt = ''; new MutationObserver(() => { const label = document.querySelector('.next-question-sent-label'); if (label) window.__sawReceipt = document.querySelector('.next-question-sent')?.textContent || 'sent'; }).observe(document.body, { subtree: true, childList: true }); true");
  await session.click('.next-question-send');
  await wait("window.__sawReceipt !== ''", 'spend answer receipt');
  report.ok('the receipt shows what was sent', await session.eval("window.__sawReceipt.includes('Approve $14.93')"), await session.eval('window.__sawReceipt'));
  const answered = await session.eval(`window.cc.promptList({ open: false }).then(reply => reply.questions.find(question => question.question_id === ${JSON.stringify(asked.spend.question_id)}))`);
  report.ok('prompt.list reads back the stored spend answer', answered?.state === 'answered' && JSON.stringify(answered.answer?.selections) === '["approve"]', { state: answered?.state, answer: answered?.answer });
  await wait("document.querySelector('.nq-card-title')?.textContent === 'Questions' || !!document.querySelector('.nq-form[data-kind=\"action\"]')", 'the card moves on after the receipt');
  if (!await session.eval("!!document.querySelector('.nq-form[data-kind=\"action\"]')")) await session.click(rowFor(action));
  await wait("document.querySelector('.nq-form')?.dataset.kind === 'action' && !!document.querySelector('.nq-later')", 'action card with its Later row');
  await session.eval("[...document.querySelectorAll('.nq-later .nq-chip')].find(chip => chip.textContent === 'In 1 hour').click(); true");
  await wait(`window.cc.promptList({ open: true }).then(reply => !!reply.questions.find(question => question.question_id === ${JSON.stringify(asked.action.question_id)} && question.snoozed_until))`, 'the action question is snoozed');
  const snoozed = await session.eval(`window.cc.promptList({ open: true }).then(reply => reply.questions.find(question => question.question_id === ${JSON.stringify(asked.action.question_id)}))`);
  const until = Date.parse(snoozed.snoozed_until);
  report.ok('prompt.list reads back snoozed_until for the Later chip and no answer', until > Date.now() + 50 * 60000 && until < Date.now() + 70 * 60000 && !snoozed.answer, { snoozed_until: snoozed.snoozed_until });
}

module.exports.typedQuestionsDaemon = typedQuestionsDaemon;
