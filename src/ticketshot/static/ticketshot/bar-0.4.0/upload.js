/**
 * Images the reviewer uploads instead of capturing: read what each file
 * really is from its first bytes, before the browser decodes it.
 */
import { t } from './i18n.js';

// Only a hint for the file picker: the bytes decide.
export const UPLOAD_TYPES = 'image/png,image/jpeg,image/webp';

function u32(b, i) { return ((b[i] << 24) >>> 0) + (b[i + 1] << 16) + (b[i + 2] << 8) + b[i + 3]; }
function u16(b, i) { return (b[i] << 8) + b[i + 1]; }
function le24(b, i) { return b[i] + (b[i + 1] << 8) + (b[i + 2] << 16); }
function ascii(b, i, n) { return String.fromCharCode.apply(null, b.subarray(i, i + n)); }

function png(b) {
  if (b.length < 24 || ascii(b, 12, 4) !== 'IHDR') return null;
  // An animated PNG says so (acTL) before its first image data.
  let animated = false;
  for (let i = 8; i + 8 <= b.length;) {
    const kind = ascii(b, i + 4, 4);
    if (kind === 'acTL') animated = true;
    if (kind === 'IDAT' || kind === 'IEND') break;
    i += 12 + u32(b, i);
  }
  return { type: 'png', width: u32(b, 16), height: u32(b, 20), animated };
}

// Start-of-frame markers carry the size; C4, C8, and CC are other segments.
function isFrame(marker) { return marker >= 0xC0 && marker <= 0xCF && ![0xC4, 0xC8, 0xCC].includes(marker); }

function jpeg(b) {
  for (let i = 2; i + 9 <= b.length;) {
    if (b[i] !== 0xFF) return null;
    const marker = b[i + 1];
    if (marker === 0xFF) { i += 1; continue; }
    if (marker === 0x01 || (marker >= 0xD0 && marker <= 0xD8)) { i += 2; continue; }
    if (isFrame(marker)) return { type: 'jpeg', width: u16(b, i + 7), height: u16(b, i + 5), animated: false };
    // Image data or the end before any size: not an image we can read.
    if (marker === 0xDA || marker === 0xD9) return null;
    i += 2 + u16(b, i + 2);
  }
  return null;
}

function webp(b) {
  if (b.length < 30) return null;
  const kind = ascii(b, 12, 4);
  if (kind === 'VP8X') {
    return { type: 'webp', width: le24(b, 24) + 1, height: le24(b, 27) + 1, animated: (b[20] & 0x02) !== 0 };
  }
  if (kind === 'VP8L' && b[20] === 0x2F) {
    const bits = (b[21] | (b[22] << 8) | (b[23] << 16) | (b[24] << 24)) >>> 0;
    return { type: 'webp', width: (bits & 0x3FFF) + 1, height: ((bits >>> 14) & 0x3FFF) + 1, animated: false };
  }
  if (kind === 'VP8 ' && b[23] === 0x9D && b[24] === 0x01 && b[25] === 0x2A) {
    return { type: 'webp', width: u16le(b, 26) & 0x3FFF, height: u16le(b, 28) & 0x3FFF, animated: false };
  }
  return null;
}

function u16le(b, i) { return b[i] + (b[i + 1] << 8); }

/** The real format, size, and animation of an image file's bytes, or null. */
export function imageHeader(bytes) {
  const b = bytes;
  if (b.length >= 8 && b[0] === 0x89 && ascii(b, 1, 3) === 'PNG') return png(b);
  if (b.length >= 4 && b[0] === 0xFF && b[1] === 0xD8 && b[2] === 0xFF) return jpeg(b);
  if (b.length >= 12 && ascii(b, 0, 4) === 'RIFF' && ascii(b, 8, 4) === 'WEBP') return webp(b);
  return null;
}

function megabytes(bytes) { return Math.max(1, Math.floor(bytes / 1048576)); }

/** Why a file of `size` bytes cannot be added, before reading it; '' if it can. */
export function sizeProblem(size, limits) {
  return size > limits.maxImageBytes ? t('it is larger than ') + megabytes(limits.maxImageBytes) + ' MB' : '';
}

/** Why a file with this header cannot be added; '' if it can. */
export function headerProblem(header, limits) {
  if (!header) return t('it is not a PNG, JPEG, or WebP image');
  if (header.animated) return t('animated images are not accepted');
  if (!header.width || !header.height) return t('it is not a valid image');
  if (header.width * header.height > limits.maxImagePixels) return t('it has too many pixels');
  return '';
}

/** Draft details of an uploaded image: what it shows is not this page. */
export function uploadDetails(when) {
  return { role: 'manual', method: 'upload', capturedAt: new Date(when).toISOString(), device: '' };
}
