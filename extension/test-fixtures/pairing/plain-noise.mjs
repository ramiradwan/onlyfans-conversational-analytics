/** Stands in for the packaged module where a test is about the exchange, not the cipher. */
export class PlainNoise {
  write_handshake() { return new Uint8Array(48); }
  read_handshake() {}
  handshake_finished() { return true; }
  enter_transport() {}
  encrypt_transport(value) { return value; }
  decrypt_transport(value) { return value; }
  close() {}
  free() {}
}
