import { createHash } from 'node:crypto';
import path from 'node:path';

export function deriveExtensionId(manifestKey) {
  if (typeof manifestKey !== 'string' || manifestKey.length === 0) {
    throw new TypeError('manifest.key must contain a base64-encoded public key');
  }
  return extensionId(Buffer.from(manifestKey, 'base64'));
}

// Chromium's GenerateIdForPath hashes native path bytes for keyless unpacked extensions.
export function unpackedExtensionId(directory) {
  const resolved = path.resolve(directory);
  return extensionId(process.platform === 'win32'
    ? Buffer.from(resolved.replace(/^[a-z]:/, drive => drive.toUpperCase()), 'utf16le')
    : Buffer.from(resolved));
}

function extensionId(bytes) {
  const digest = createHash('sha256').update(bytes).digest();
  const alphabet = 'abcdefghijklmnop';
  return [...digest.subarray(0, 16)]
    .map((byte) => `${alphabet[byte >>> 4]}${alphabet[byte & 0x0f]}`)
    .join('');
}
