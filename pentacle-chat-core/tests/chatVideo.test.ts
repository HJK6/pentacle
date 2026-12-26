// Videos in chat: the shared checker and labels (not yet run).
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

import { chatVideoAttachment, chatVideoDurationLabel, chatVideoSizeLabel } from '../src/index.ts';

const fixture = JSON.parse(readFileSync(new URL('./fixtures/chat_video_attachment_v1.json', import.meta.url), 'utf8'));

for (const row of fixture.valid) {
  test(`video checker accepts: ${row.name}`, () => {
    const video = chatVideoAttachment(row.attachment);
    assert.ok(video);
    assert.equal(video.filename, row.expect_filename);
    assert.equal(video.upload_id, row.attachment.upload_id);
    assert.deepEqual(video.still, row.attachment.still);
    assert.deepEqual([chatVideoDurationLabel(video.duration_ms), chatVideoSizeLabel(video.size)], row.expect_labels);
  });
}

for (const row of fixture.invalid) {
  test(`video checker refuses: ${row.name}`, () => {
    assert.equal(chatVideoAttachment(row.attachment), null);
  });
}

test('video checker refuses pictures, files and junk without throwing', () => {
  assert.equal(chatVideoAttachment({ key: 'a'.repeat(64), mime: 'image/png' }), null);
  assert.equal(chatVideoAttachment({ key: 'a'.repeat(64), mime: 'application/pdf', size: 10 }), null);
  assert.equal(chatVideoAttachment(null), null);
  assert.equal(chatVideoAttachment(undefined), null);
  assert.equal(chatVideoAttachment({ ...fixture.valid[0].attachment, still: 'x' } as never), null);
});

test('video labels: length as m:ss or h:mm:ss, size in whole MB rounded up', () => {
  assert.equal(chatVideoDurationLabel(24_000), '0:24');
  assert.equal(chatVideoDurationLabel(725_000), '12:05');
  assert.equal(chatVideoDurationLabel(3_723_000), '1:02:03');
  assert.equal(chatVideoSizeLabel(311_000_001), '312 MB');
  assert.equal(chatVideoSizeLabel(200_000_000), '200 MB');
  assert.equal(chatVideoSizeLabel(1), '1 MB');
});
