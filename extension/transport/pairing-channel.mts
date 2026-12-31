// The encrypted channel that carries one pairing exchange, per "Channel" in
// docs/companion-pairing-contract.md. Every frame is binary.
import type { SnowSession as PackagedSession } from "../vendor/companion-snow/ofca_snow_wasm.js";
import type { LoopbackSocket } from "./companion-channel.mts";
import {
  PairingFailure,
  digest,
  encodeMessage,
  isSmallOrder,
  requirePairing,
  sameBytes,
  sessionPrologue,
} from "./pairing-contract.mts";

export const PAIRING_CHANNEL_LABEL = "ofca-companion-pairing-channel/v1";
const enc = new TextEncoder();

type Wire = Pick<LoopbackSocket, "send" | "receive" | "onClose">;
interface ChannelOptions {
  wire: Wire;
  SnowSession: typeof PackagedSession;
  peerKey: Uint8Array;
  loadPrivateKey: () => Promise<Uint8Array>;
}

export const pairingChannelPrologue = async () =>
  sessionPrologue(await digest(enc.encode(PAIRING_CHANNEL_LABEL)));

/** Send this attempt's Noise key and return the key of the claimed window. */
export async function exchangeChannelKeys(wire: Wire, publicKey: Uint8Array) {
  await wire.send(publicKey);
  const peerKey = await wire.receive();
  requirePairing(
    peerKey.length === 32 && !isSmallOrder(peerKey) && !sameBytes(peerKey, publicKey),
    "pairing_key_refused",
  );
  return peerKey;
}

/** Complete the handshake as initiator; the wire's end also ends the channel. */
export async function openPairingChannel({ wire, SnowSession, peerKey, loadPrivateKey }: ChannelOptions) {
  const prologue = await pairingChannelPrologue();
  const privateKey = await loadPrivateKey();
  let session: PackagedSession | null = null;
  try {
    session = new SnowSession(true, privateKey, peerKey, prologue);
  } catch {
    throw new PairingFailure("pairing_key_refused");
  } finally {
    privateKey.fill(0);
  }
  const unsubscribe = wire.onClose(close);
  function close() {
    const ending = session;
    session = null;
    unsubscribe?.();
    ending?.free();
  }
  function guarded<T>(operation: (session: PackagedSession) => T, code: string) {
    try {
      requirePairing(session);
      return operation(session);
    } catch {
      close();
      throw new PairingFailure(code);
    }
  }
  try {
    await wire.send(guarded((current) => current.write_handshake(), "pairing_key_refused"));
    const reply = await wire.receive();
    guarded((current) => {
      // The module refuses a payload, so only a bare 48-byte handshake passes.
      current.read_handshake(reply);
      requirePairing(current.handshake_finished());
      current.enter_transport();
    }, "pairing_key_refused");
  } catch (error) {
    close();
    throw error;
  }
  return Object.freeze({
    close,
    /** Seal one pairing message as one record. */
    async send(message: unknown) {
      await wire.send(guarded(
        (current) => current.encrypt_transport(enc.encode(encodeMessage(message))),
        "pairing_message_invalid",
      ));
    },
    /** Open the next record; the caller parses it under its message schema. */
    async receive(timeoutMs?: number) {
      const record = await wire.receive(timeoutMs);
      return guarded((current) => current.decrypt_transport(record), "pairing_message_invalid");
    },
  });
}
