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

// Every test runs on this day, later than the days in the fixtures. The clock runs on from here,
// and a test that needs another time sets its own.
const RealDate = Date;
const shift = RealDate.parse('2026-12-30T12:00:00Z') - RealDate.now();
const now = () => RealDate.now() + shift;
globalThis.Date = class extends RealDate {
  constructor(...values: unknown[]) { super(...(values.length ? values : [now()]) as [number]); }
  static now = now;
} as DateConstructor;
