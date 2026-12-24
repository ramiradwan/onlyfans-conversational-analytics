import { createHash } from 'node:crypto';

// Web Crypto hashes on another thread, which a fake clock doesn't wait for.
Object.defineProperty(crypto.subtle, 'digest', {
  configurable: true,
  writable: true,
  value: async (algorithm: string, data: BufferSource) => {
    const bytes = ArrayBuffer.isView(data) ? new Uint8Array(data.buffer, data.byteOffset, data.byteLength) : new Uint8Array(data);
    return new Uint8Array(createHash(algorithm).update(bytes).digest()).buffer;
  },
});
