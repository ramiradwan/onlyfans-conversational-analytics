// The pinned wasm-bindgen release ships JS and WASM only. Keep its vendor directory byte-for-byte intact.
declare module '*/vendor/companion-snow/ofca_snow_wasm.js' {
  export default function initialize(options: { module_or_path: string }): Promise<unknown>;
  export function generate_static_keypair(): Uint8Array;
  export class SnowSession {
    constructor(initiator: boolean, local: Uint8Array, remote: Uint8Array, prologue: Uint8Array);
    close(): void;
    free(): void;
    handshake_finished(): boolean;
    handshake_hash(): Uint8Array;
    read_handshake(frame: Uint8Array): void;
    write_handshake(): Uint8Array;
    enter_transport(): void;
    decrypt_transport(frame: Uint8Array): Uint8Array;
    encrypt_transport(plaintext: Uint8Array): Uint8Array;
    profile(): string;
  }
}
