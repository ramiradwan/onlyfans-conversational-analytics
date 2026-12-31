// The desktop end of one pairing channel, in process, for tests.
import { pairingChannelPrologue } from "../../transport/pairing-channel.mts";
import {
  b64u, grantDigest, key32, normalizeSignature, pairingDigest, proofMessage, transcriptOf,
} from "../../transport/pairing-contract.mts";
import { PlainNoise } from "./plain-noise.mjs";
import { fixtureMaterial, fixturePrivateJwk, vector } from "./vendored-vector.mjs";

const encode = (message) => new TextEncoder().encode(typeof message === "string" ? message : JSON.stringify(message));
const installationKey = await crypto.subtle.importKey("jwk",
  fixturePrivateJwk(vector.fixture_labels.installation_key, vector.offer.installation_jwk),
  { name: "ECDSA", namedCurve: "P-256" }, false, ["sign"]);

export const DESKTOP_NOISE_KEY = key32(vector.offer.brain_noise_key);

export { PlainNoise };

/** The vector's offer, signed for this request. */
export async function signedOffer(request, changes = {}) {
  const offer = { ...structuredClone(vector.offer), ...changes };
  const digest = await pairingDigest(await transcriptOf(request, offer, vector.expected.identity,
    await grantDigest(offer.creator_account_binding, offer.installation_grant)));
  offer.brain_proof = b64u(normalizeSignature(new Uint8Array(await crypto.subtle.sign(
    { name: "ECDSA", hash: "SHA-256" }, installationKey, proofMessage("brain", digest)))));
  return offer;
}

/**
 * A pairing socket whose peer answers in place. `answer` gets each opened
 * message; `frame` may replace a numbered desktop frame, or close the wire.
 */
export function desktopWire({ SnowSession = PlainNoise, answer = () => new Promise(() => {}),
  frame = (_number, bytes) => bytes, prologue, signal } = {}) {
  const listeners = new Set(), sent = [], messages = [];
  const ending = Promise.withResolvers();
  ending.promise.catch(() => {});
  let session = null, number = 0, closed = false, closeReason = null;
  const wire = {
    sent, messages,
    get closed() { return closed; },
    get closeReason() { return closeReason; },
    close(reason = null) {
      if (closed) return;
      closed = true;
      closeReason = reason;
      ending.reject(new Error("companion_session_refused"));
      for (const listener of listeners) listener();
    },
    onClose(listener) { listeners.add(listener); return () => listeners.delete(listener); },
    async send(bytes) {
      if (closed) throw new Error("companion_session_refused");
      if (!(bytes instanceof Uint8Array)) throw new TypeError("a pairing frame is binary");
      sent.push(bytes.slice());
    },
    async receive() {
      if (closed) return ending.promise;
      number += 2;
      const reply = await Promise.race([respond(), ending.promise]);
      const changed = frame(number, reply, wire);
      return Promise.race([ending.promise, changed]);
    },
  };
  async function respond() {
    if (number === 2) return DESKTOP_NOISE_KEY.slice();
    if (number === 4) {
      session = new SnowSession(false, fixtureMaterial(vector.fixture_labels.brain_noise_key), sent[0],
        prologue ?? await pairingChannelPrologue());
      session.read_handshake(sent[1]);
      const reply = session.write_handshake();
      session.enter_transport();
      return reply;
    }
    const message = JSON.parse(new TextDecoder().decode(session.decrypt_transport(sent.at(-1))));
    messages.push(message);
    return session.encrypt_transport(encode(await answer(message)));
  }
  signal?.addEventListener("abort", () => wire.close(), { once: true });
  return wire;
}
