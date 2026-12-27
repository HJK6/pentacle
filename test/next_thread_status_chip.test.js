'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const { JSDOM } = require('jsdom');
const { mountChatFrame } = require('../renderer/next/chat_frame');
const { mountThreadStatus } = require('../renderer/next/thread_summary_view');

const css = fs.readFileSync(require.resolve('../renderer/next/style.css'), 'utf8');

for (const theme of ['dark', 'light']) {
  test('thread Status stays compact before the separate Close action in ' + theme, t => {
    const { window } = new JSDOM('<main class="card threads-detail"></main>');
    const { document } = window;
    document.documentElement.dataset.theme = theme;
    const style = document.createElement('style');
    style.textContent = css;
    document.head.append(style);
    const root = document.querySelector('main');
    let closed = 0;
    const frame = mountChatFrame(root, { subject: 'thread', onClose: () => closed++,
      onSwitch() {}, onFullScreen() {} });
    const status = mountThreadStatus(root, frame);
    t.after(() => { status.destroy(); window.close(); });
    status.update({ waiting: true });
    const chip = frame.head.querySelector('[aria-label="Status"]');
    const measure = () => {
      const appearance = window.getComputedStyle(chip);
      return { beforeClose: chip.nextElementSibling === frame.closeButton,
        height: appearance.height, size: appearance.fontSize, lineHeight: appearance.lineHeight };
    };
    const normal = measure();
    assert.equal(chip.querySelector('.thread-status-chip-attention').hidden, false);
    assert.equal(chip.querySelector('svg, [class*=ring]'), null);
    chip.click();
    const pressed = measure();
    assert.equal(chip.getAttribute('aria-pressed'), 'true');
    assert.equal(chip.querySelector('.thread-status-chip-close').hidden, false);
    chip.dispatchEvent(new window.KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    assert.equal(document.activeElement, chip);
    assert.equal(chip.getAttribute('aria-pressed'), 'false');
    assert.equal(closed, 0);
    frame.closeButton.click();
    assert.equal(closed, 1);
    const expected = { beforeClose: true, height: '34px', size: '13.5px', lineHeight: '1' };
    assert.deepEqual({ normal, pressed }, { normal: expected, pressed: expected });
  });
}
