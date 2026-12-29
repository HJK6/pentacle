// Videos in chat: the one checker every client draws a video through.
// Anything that fails it is drawn as today's unsupported attachment. The size
// limit for sending comes from the service settings and is never written here;
// these bounds only keep a damaged or hostile row from breaking the chat.
import type { ChatAttachment, ChatVideoStill } from '../types/pentacle';

export interface ChatVideo {
  key: string;
  mime: 'video/mp4';
  size: number;
  filename: string;
  upload_id: string;
  duration_ms: number;
  width: number;
  height: number;
  still: ChatVideoStill;
}

const SHA256 = /^[0-9a-f]{64}$/;
const VIDEO_ID = /^vid-[0-9a-f]{32}$/;
const MAX_DIMENSION = 16384;
const MAX_DURATION_MS = 24 * 60 * 60 * 1000;
const MAX_STILL_BYTES = 25 * 1024 * 1024;

const whole = (n: unknown, max = Number.MAX_SAFE_INTEGER): n is number =>
  Number.isSafeInteger(n) && (n as number) > 0 && (n as number) <= max;

export function chatVideoFilename(name: unknown): string {
  const base = String(name ?? '').split(/[\\/]/).pop()!.replace(/[\u0000-\u001f\u007f]/g, '').trim();
  return base.slice(0, 255) || 'Video';
}

/** The video facts of an attachment, or null when it is not a well-formed video. */
export function chatVideoAttachment(attachment: Partial<ChatAttachment> | null | undefined): ChatVideo | null {
  if (!attachment || typeof attachment !== 'object') return null;
  const { key, mime, size, filename, upload_id, duration_ms, width, height, still } = attachment;
  if (mime !== 'video/mp4' || typeof key !== 'string' || !SHA256.test(key)) return null;
  if (typeof upload_id !== 'string' || !VIDEO_ID.test(upload_id)) return null;
  if (!whole(size) || !whole(duration_ms, MAX_DURATION_MS) || !whole(width, MAX_DIMENSION) || !whole(height, MAX_DIMENSION)) return null;
  if (!still || typeof still !== 'object' || still.mime !== 'image/jpeg' || typeof still.key !== 'string' || !SHA256.test(still.key)) return null;
  if (!whole(still.bytes, MAX_STILL_BYTES) || !whole(still.width, MAX_DIMENSION) || !whole(still.height, MAX_DIMENSION)) return null;
  return {
    key, mime, size, filename: chatVideoFilename(filename), upload_id, duration_ms, width, height,
    still: { key: still.key, mime: still.mime, bytes: still.bytes, width: still.width, height: still.height },
  };
}

/** "1:00", "12:05", "1:02:03". */
export function chatVideoDurationLabel(durationMs: number): string {
  const total = Math.max(0, Math.round(durationMs / 1000));
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = String(total % 60).padStart(2, '0');
  return h ? `${h}:${String(m).padStart(2, '0')}:${s}` : `${m}:${s}`;
}

/** Decimal megabytes, rounded up, as in "This video is 312 MB." */
export function chatVideoSizeLabel(bytes: number): string {
  return `${Math.max(1, Math.ceil(bytes / 1_000_000))} MB`;
}

/** Include malformed video references in the guarded path, never the image fallback. */
export function hasChatVideo(attachments: readonly ChatAttachment[] | undefined): boolean {
  return Array.isArray(attachments) && attachments.some(item =>
    item?.mime === 'video/mp4' || (typeof item?.upload_id === 'string' && item.upload_id.startsWith('vid-')));
}

export function sameChatVideo(left?: readonly ChatAttachment[], right?: readonly ChatAttachment[]): boolean {
  if (!Array.isArray(left) || !Array.isArray(right) || left.length !== 1 || right.length !== 1) return false;
  const a = left[0], b = right[0];
  return a?.mime === 'video/mp4' && b?.mime === a.mime && typeof a.key === 'string' && SHA256.test(a.key)
    && typeof a.upload_id === 'string' && VIDEO_ID.test(a.upload_id)
    && b.key === a.key && b.upload_id === a.upload_id;
}
