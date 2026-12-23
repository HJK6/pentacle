// Shared display order for known times, followed by untimed recovery rows.
export function compareTranscriptTimes(left: number, right: number): number {
  if (Number.isFinite(left)) return Number.isFinite(right) ? left - right : -1;
  return Number.isFinite(right) ? 1 : 0;
}
