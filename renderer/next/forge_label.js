'use strict';

// Keep edge and tool clearances identical on each side of the projected part.
function placeForgeLabel({ left, right, top, bottom }, { width, height }, { width: w, height: h }) {
  const gap = 18, inset = 12, lower = height - 66;
  const clamp = (minimum, maximum, value) => Math.max(minimum, Math.min(maximum, value));
  const x = clamp(inset, width - w - inset, (left + right - w) / 2);
  const y = clamp(inset, lower - h, (top + bottom) / 2 - 26);
  if (right + gap + w < width - inset) return { left: Math.max(inset, right + gap), top: y };
  if (left - gap - w > inset) return { left: Math.min(width - w - inset, left - gap - w), top: y };
  if (bottom + gap + h < lower) return { left: x, top: Math.max(inset, bottom + gap) };
  if (top - gap - h > inset) return { left: x, top: Math.min(lower - h, top - gap - h) };
  return { left: inset, top: inset };
}

module.exports = { placeForgeLabel };
