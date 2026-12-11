/*
 * Draw marks (pen, arrow, rectangle, text, and redaction) and flatten
 * the image in the browser. The server never receives pixels hidden
 * by redaction.
 */
import { t } from './i18n.js';

export function rectOf(op) {
  return { x: Math.min(op.x1, op.x2), y: Math.min(op.y1, op.y2),
           w: Math.abs(op.x2 - op.x1), h: Math.abs(op.y2 - op.y1) };
}

export function isRedaction(op) { return op.t === 'redact' || op.t === 'redact-brush'; }

export function redactionCount(ops) { return (ops || []).filter(isRedaction).length; }

/** Path points, including the minimum segment for a single point. */
export function strokeRoute(pts) {
  if (!pts.length) return [];
  return pts.length === 1 ? [pts[0], [pts[0][0] + 0.1, pts[0][1] + 0.1]] : pts;
}

function strokePath(ctx, pts) {
  const route = strokeRoute(pts);
  if (!route.length) return;
  ctx.beginPath();
  ctx.moveTo(route[0][0], route[0][1]);
  for (let i = 1; i < route.length; i++) ctx.lineTo(route[i][0], route[i][1]);
  ctx.stroke();
}

function drawStroke(ctx, op) {
  ctx.strokeStyle = op.color;
  ctx.lineWidth = op.w;
  strokePath(ctx, op.pts);
}

/** Arrow points before drawing. */
export function arrowGeometry(op) {
  const angle = Math.atan2(op.y2 - op.y1, op.x2 - op.x1);
  const head = Math.max(12, op.w * 4.5);
  return {
    shaft: [op.x2 - Math.cos(angle) * head * 0.7, op.y2 - Math.sin(angle) * head * 0.7],
    left: [op.x2 - head * Math.cos(angle - Math.PI / 7),
      op.y2 - head * Math.sin(angle - Math.PI / 7)],
    right: [op.x2 - head * Math.cos(angle + Math.PI / 7),
      op.y2 - head * Math.sin(angle + Math.PI / 7)]
  };
}

function drawArrow(ctx, op) {
  const points = arrowGeometry(op);
  ctx.strokeStyle = op.color;
  ctx.fillStyle = op.color;
  ctx.lineWidth = op.w;
  ctx.beginPath();
  ctx.moveTo(op.x1, op.y1);
  ctx.lineTo(...points.shaft);
  ctx.stroke();
  ctx.beginPath();
  ctx.moveTo(op.x2, op.y2);
  ctx.lineTo(...points.left);
  ctx.lineTo(...points.right);
  ctx.closePath();
  ctx.fill();
}

function drawBox(ctx, op) {
  const b = rectOf(op);
  ctx.strokeStyle = op.color;
  ctx.lineWidth = op.w;
  ctx.strokeRect(b.x, b.y, b.w, b.h);
}

/** Inner rectangle of the redaction border. */
export function redactionBorder(op) {
  const rect = rectOf(op);
  const width = Math.max(1, op.k);
  return { x: rect.x + width / 2, y: rect.y + width / 2,
    w: Math.max(0, rect.w - width), h: Math.max(0, rect.h - width), width };
}

function drawRedaction(ctx, op) {
  const r = rectOf(op);
  const border = redactionBorder(op);
  ctx.fillStyle = op.color;
  ctx.fillRect(r.x, r.y, r.w, r.h);
// A subtle dotted border shows the reviewer where content was hidden,
// without looking like a gap in the design.
  ctx.setLineDash([op.k * 4, op.k * 3]);
  ctx.lineWidth = border.width;
  ctx.strokeStyle = 'rgba(80, 80, 80, 0.55)';
  ctx.strokeRect(border.x, border.y, border.w, border.h);
}

const LINE_HEIGHT = 1.25;

/** Position of each marked text line, as typed (marks without a box). */
export function textLines(op) {
  return String(op.text).split('\n').map((text, index) =>
    ({ text, x: op.x, y: op.y + index * op.size * LINE_HEIGHT }));
}

/** Split a word wider than a line into pieces that fit. */
function splitWord(word, maxWidth, measure) {
  const pieces = [];
  let piece = '';
  for (const char of word) {
    if (piece && measure(piece + char) > maxWidth) { pieces.push(piece); piece = ''; }
    piece += char;
  }
  return piece ? pieces.concat(piece) : pieces;
}

/** Lines of one paragraph no wider than `maxWidth`, breaking at spaces. */
export function wrapParagraph(paragraph, maxWidth, measure) {
  const lines = [];
  let line = '';
  for (const word of paragraph.split(/ +/).filter(Boolean)) {
    const pieces = measure(word) > maxWidth ? splitWord(word, maxWidth, measure) : [word];
    for (const piece of pieces) {
      const joined = line ? line + ' ' + piece : piece;
      if (line && measure(joined) > maxWidth) { lines.push(line); line = piece; } else line = joined;
    }
  }
  return lines.concat(line);
}

/**
 * Lines of a text mark inside its box: wrapped to `maxW`, and lifted so the
 * block ends above `maxY`. A mark saved before boxes existed draws as typed.
 */
export function textLayout(op, measure) {
  if (!op.maxW) return textLines(op);
  const texts = String(op.text).split('\n')
    .flatMap((paragraph) => wrapParagraph(paragraph, op.maxW, measure));
  const height = op.size * LINE_HEIGHT;
  const top = op.maxY ? Math.max(0, Math.min(op.y, op.maxY - texts.length * height)) : op.y;
  return texts.map((text, index) => ({ text, x: op.x, y: top + index * height }));
}

/** Texts of the text marks no later redaction can cover, in drawing order. */
export function visibleTexts(ops) {
  const list = ops || [];
  let last = -1;
  list.forEach(function (op, index) { if (isRedaction(op)) last = index; });
  return list.filter((op, index) => op.t === 'text' && index > last).map((op) => String(op.text));
}

export function textFont(size) {
  return '600 ' + size + 'px system-ui, -apple-system, "Segoe UI", sans-serif';
}

function drawText(ctx, op) {
  ctx.font = textFont(op.size);
  ctx.textBaseline = 'top';
  ctx.lineWidth = Math.max(2, op.size / 5);
  ctx.strokeStyle = op.color === '#ffffff' ? '#111111' : '#ffffff';
  textLayout(op, (text) => ctx.measureText(text).width).forEach(function (line) {
    ctx.strokeText(line.text, line.x, line.y);
    ctx.fillStyle = op.color;
    ctx.fillText(line.text, line.x, line.y);
  });
}

const PAINTERS = {
  pen: drawStroke,
  'redact-brush': drawStroke,
  arrow: drawArrow,
  box: drawBox,
  redact: drawRedaction,
  text: drawText
};

export function drawOp(ctx, op) {
  const paint = PAINTERS[op.t];
  if (!paint) return;
  ctx.save();
  ctx.lineCap = 'round';
  ctx.lineJoin = 'round';
  paint(ctx, op);
  ctx.restore();
}

export function toBlob(canvas) {
  return new Promise(function (resolve, reject) {
    canvas.toBlob(function (blob) {
      if (blob) return resolve(blob);
      canvas.toBlob(function (png) {
        return png ? resolve(png) : reject(new Error(t('Could not generate the image.')));
      }, 'image/png');
    }, 'image/webp', 0.92);
  });
}

export function loadImage(blob) {
  return new Promise(function (resolve, reject) {
    const url = URL.createObjectURL(blob);
    const img = new Image();
    img.onload = function () { resolve({ img: img, url: url }); };
    img.onerror = function () { URL.revokeObjectURL(url); reject(new Error(t('Could not open the image.'))); };
    img.src = url;
  });
}

/** Flatten the image and marks into one bitmap, optionally resized. */
export function flatten(blob, ops, maxWidth) {
  return loadImage(blob).then((loaded) => flattenLoaded(loaded, ops, maxWidth));
}

/** Target dimensions for flattening. */
export function flattenedSize(width, height, maxWidth) {
  const ratio = maxWidth ? Math.min(1, maxWidth / width) : 1;
  return { width: Math.round(width * ratio), height: Math.round(height * ratio), ratio: ratio };
}

/** Draw an image and its marks on a new canvas at `ratio`. */
function drawFlat(img, ops, ratio) {
  const canvas = document.createElement('canvas');
  canvas.width = Math.max(1, Math.round(img.naturalWidth * ratio));
  canvas.height = Math.max(1, Math.round(img.naturalHeight * ratio));
  const ctx = canvas.getContext('2d');
  ctx.scale(ratio, ratio);
  ctx.drawImage(img, 0, 0);
  (ops || []).forEach(function (op) { drawOp(ctx, op); });
  return canvas;
}

/** An already flattened canvas, at `ratio`, on white (JPEG has no transparency). */
function scaledOnWhite(source, ratio) {
  const canvas = document.createElement('canvas');
  canvas.width = Math.max(1, Math.round(source.width * ratio));
  canvas.height = Math.max(1, Math.round(source.height * ratio));
  const ctx = canvas.getContext('2d');
  ctx.fillStyle = '#ffffff';
  ctx.fillRect(0, 0, canvas.width, canvas.height);
  ctx.drawImage(source, 0, 0, canvas.width, canvas.height);
  return canvas;
}

function flattenLoaded(loaded, ops, maxWidth) {
  const img = loaded.img;
  const size = flattenedSize(img.naturalWidth, img.naturalHeight, maxWidth);
  const canvas = drawFlat(img, ops, size.ratio);
  URL.revokeObjectURL(loaded.url);
  return toBlob(canvas);
}

const JPEG_QUALITY = 0.9;
const SHRINK_TRIES = 3;

function jpegBlob(canvas) {
  return new Promise(function (resolve, reject) {
    canvas.toBlob(function (blob) {
      return blob ? resolve(blob) : reject(new Error(t('Could not generate the image.')));
    }, 'image/jpeg', JPEG_QUALITY);
  });
}

/** A smaller scale for an image of `size` bytes to fit in `limit` bytes. */
export function shrunkRatio(ratio, size, limit) {
  return ratio * Math.sqrt(limit / size) * 0.9;
}

/**
 * Flatten within `maxBytes`. As usual first; then as JPEG on white, where
 * transparency would turn black; then smaller, a few times. The marks are
 * drawn once, at full size, and only that result is made smaller: a thin
 * redaction redrawn on a smaller image could let what it hides show
 * through. Drawing on a canvas also leaves out everything but the pixels
 * (location included).
 */
export async function flattenWithin(blob, ops, maxBytes) {
  const loaded = await loadImage(blob);
  try {
    const full = drawFlat(loaded.img, ops, 1);
    let out = await toBlob(full);
    if (!maxBytes || !(out.size > maxBytes)) return out;
    let ratio = 1;
    out = await jpegBlob(scaledOnWhite(full, ratio));
    for (let i = 0; i < SHRINK_TRIES && out.size > maxBytes; i += 1) {
      ratio = shrunkRatio(ratio, out.size, maxBytes);
      out = await jpegBlob(scaledOnWhite(full, ratio));
    }
    if (out.size > maxBytes) throw new Error(t('it is still too large after making it smaller'));
    return out;
  } finally {
    URL.revokeObjectURL(loaded.url);
  }
}
