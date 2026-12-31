import {
  type PairingIdentity,
  type PairingMessage,
  PAIRING_WINDOW_SECONDS,
  PairingFailure,
  b64u,
  digest,
  key32,
  publicJwk,
  requirePairing,
  sameBytes,
  thumbprint,
  verifyOffer,
} from "../transport/pairing-contract.mts";
import type { GrantTrust } from "../transport/grant-verifier.mts";
import { signPairingProof } from "./companion-agent-identity.mts";

export const PAIRING_STORE_FORMAT = "ofca-companion-pairing/v2";
/** Kept the identity in clear and keyed highWater by installation_id. */
const PREVIOUS_FORMAT = "ofca-companion-pairing/v1";
const IDENTITY_PURPOSE = "ofca-companion-pairing-identity/v1";
const ID = /^[A-Za-z0-9][A-Za-z0-9._~-]{0,127}$/u;
const encoder = new TextEncoder();

interface StoredOffer {
  pairingId: string;
  generation: number;
  /** The verified PairingIdentity, sealed for this pairing. */
  sealedIdentity: Sealed;
  /** The SHA-256 that keys highWater. */
  installationDigest: string;
  brainNoiseKey: string;
  pairingDigest: Uint8Array<ArrayBuffer>;
  grantDigest: Uint8Array<ArrayBuffer>;
  comparisonCode: string;
}
/** AES-GCM under the store's non-exportable wrapping key. */
interface Sealed {
  iv: Uint8Array<ArrayBuffer>;
  encrypted: ArrayBuffer;
}
interface CommitToken {
  requestId: string;
  epoch: number;
}
interface Pending extends Sealed, CommitToken {
  request: PairingMessage<"pair.request">;
  started: number;
  deadline: number;
  offer: StoredOffer | null;
}
interface Pin extends StoredOffer, Sealed {
  agentInstallationId: string;
  committedAt: number;
}
interface PairingState {
  format: typeof PAIRING_STORE_FORMAT;
  identity: CryptoKeyPair;
  wrapping: CryptoKey;
  pending: Pending | null;
  pin: Pin | null;
  epoch: number;
  highWater: Record<string, number>;
}
interface PreviousState extends Omit<PairingState, "format" | "pin"> {
  format: typeof PREVIOUS_FORMAT;
  pin: Omit<Pin, "sealedIdentity" | "installationDigest"> & { identity: PairingIdentity } | null;
}
// The root is written by this module. Check the version and envelope before
// using it. Each transition checks its own pending or saved pairing fields.
function isPairingRoot(value: unknown): value is PairingState | PreviousState {
  return typeof value === "object" && value !== null
    && "format" in value && (value.format === PAIRING_STORE_FORMAT || value.format === PREVIOUS_FORMAT)
    && "epoch" in value && Number.isSafeInteger(value.epoch)
    && "identity" in value && typeof value.identity === "object" && value.identity !== null
    && "wrapping" in value && typeof value.wrapping === "object" && value.wrapping !== null
    && "highWater" in value && typeof value.highWater === "object" && value.highWater !== null
    && "pending" in value && typeof value.pending === "object"
    && "pin" in value && typeof value.pin === "object";
}
interface Options {
  indexedDB?: IDBFactory;
  name?: string;
  clock?: () => number;
}
interface Controls {
  signal?: AbortSignal | undefined;
  assertCurrent?: () => void;
}
interface PairingKeys {
  publicKey: Uint8Array<ArrayBuffer>;
  privateKey: Uint8Array<ArrayBuffer>;
}
export type PairingStore = Awaited<ReturnType<typeof openPairingStore>>;

const installationDigest = async (installationId: string) => b64u(await digest(encoder.encode(installationId)));
const generationFloor = (highWater: Record<string, number>, installation: string) =>
  Object.hasOwn(highWater, installation) ? highWater[installation] ?? 0 : 0;
const identityContext = (pairingId: string) => encoder.encode(`${IDENTITY_PURPOSE}\0${pairingId}`);

/** The stored form of a verified identity: nothing in it is readable without the wrapping key. */
async function sealIdentity(wrapping: CryptoKey, pairingId: string, identity: PairingIdentity) {
  const iv = crypto.getRandomValues(new Uint8Array(12));
  return {
    installationDigest: await installationDigest(identity.installation_id),
    sealedIdentity: { iv, encrypted: await crypto.subtle.encrypt(
      { name: "AES-GCM", iv, additionalData: identityContext(pairingId) },
      wrapping,
      encoder.encode(JSON.stringify(identity)),
    ) },
  };
}
async function openIdentity(wrapping: CryptoKey, { pairingId, sealedIdentity: { iv, encrypted } }: StoredOffer) {
  try {
    const bytes = await crypto.subtle.decrypt(
      { name: "AES-GCM", iv, additionalData: identityContext(pairingId) }, wrapping, encrypted);
    return JSON.parse(new TextDecoder().decode(bytes)) as PairingIdentity;
  } catch {
    throw new PairingFailure("pairing_key_refused");
  }
}

// Agent pairing state: one pending pairing, at most one pin, and the admitted
// generation high-water per Brain installation. The store has no network
// ingress; the composition layer carries pairing frames and session records.
async function openPairingStoreImpl({
  indexedDB = globalThis.indexedDB,
  name = "ofca-companion-pairing-v1",
  clock = () => Math.floor(Date.now() / 1000),
}: Options = {}) {
  const db = await new Promise<IDBDatabase>((resolve, reject) => {
    let refused = false;
    const fail = () => {
      refused = true;
      clearTimeout(timer);
      reject(new PairingFailure("pairing_storage_refused"));
    };
    const timer = setTimeout(fail, 5000);
    const request = indexedDB.open(name, 1);
    request.onupgradeneeded = () => {
      if (refused) request.transaction?.abort();
      else request.result.createObjectStore("state");
    };
    request.onsuccess = () => {
      clearTimeout(timer);
      if (refused) request.result.close();
      else resolve(request.result);
    };
    request.onerror = request.onblocked = fail;
  });
  const listeners = new Set<() => void>();
  const invalidate = () => {
    for (const close of listeners) {
      try {
        close();
      } catch {}
    }
    listeners.clear();
  };
  db.onversionchange = () => {
    invalidate();
    db.close();
  };
  function rootTransaction<T>(
    mode: "readonly" | "readwrite",
    update: (state: PairingState | PreviousState) => T,
    signal?: AbortSignal,
    initial?: PairingState,
  ) {
    return new Promise<T>((resolve, reject) => {
      if (signal?.aborted) {
        reject(new PairingFailure("pairing_cancelled"));
        return;
      }
      let tx: IDBTransaction;
      let result: T;
      let error: PairingFailure | undefined;
      try {
        tx = db.transaction("state", mode);
      } catch {
        reject(new PairingFailure("pairing_storage_refused"));
        return;
      }
      const abort = () => {
        try {
          tx.abort();
        } catch {}
      };
      const expires = performance.now() + 5000;
      const timer = setTimeout(abort, 5000);
      signal?.addEventListener("abort", abort, { once: true });
      const clean = () => {
        clearTimeout(timer);
        signal?.removeEventListener("abort", abort);
      };
      tx.oncomplete = () => {
        clean();
        resolve(result);
      };
      tx.onabort = tx.onerror = () => {
        clean();
        reject(error ?? new PairingFailure("pairing_storage_refused"));
      };
      const store = tx.objectStore("state"),
        read = store.get("root");
      read.onsuccess = () => {
        try {
          requirePairing(!signal?.aborted && performance.now() < expires);
          const state: unknown = read.result === undefined ? initial : read.result;
          requirePairing(isPairingRoot(state), "pairing_storage_refused");
          result = update(state);
          // IndexedDB must commit the same state the synchronous callback checked.
          requirePairing(!result || typeof result !== "object" || !("then" in result));
          if (mode === "readwrite") store.put(state, "root");
        } catch (e) {
          error =
            e instanceof PairingFailure
              ? e
              : new PairingFailure("pairing_storage_refused");
          abort();
        }
      };
    });
  }
  function transaction<T>(mode: "readonly" | "readwrite", update: (state: PairingState) => T, signal?: AbortSignal) {
    return rootTransaction(mode, (state) => {
      requirePairing(state.format === PAIRING_STORE_FORMAT, "pairing_storage_refused");
      return update(state);
    }, signal);
  }
  const read = () => transaction("readonly", state => state);
  // CryptoKey structured cloning preserves non-exportability across worker restarts.
  const candidate = await crypto.subtle.generateKey(
    { name: "ECDSA", namedCurve: "P-256" },
    false,
    ["sign", "verify"],
  );
  const wrapping = await crypto.subtle.generateKey(
    { name: "AES-GCM", length: 256 },
    false,
    ["encrypt", "decrypt"],
  );
  const root = await rootTransaction("readwrite", (state) => state, undefined, {
    format: PAIRING_STORE_FORMAT,
    identity: candidate,
    wrapping,
    epoch: 0,
    pending: null,
    pin: null,
    highWater: {},
  });
  if (root.format === PREVIOUS_FORMAT) await sealPrevious(root);

  // A transaction cannot wait for crypto, so the write checks that the pairing
  // sealed here is still the stored one. An unfinished pairing is dropped.
  async function sealPrevious({ epoch, wrapping, pin, highWater }: PreviousState) {
    let sealedPin: Pin | null = null;
    if (pin) {
      const { identity, ...rest } = pin;
      sealedPin = { ...rest, ...await sealIdentity(wrapping, pin.pairingId, identity) };
    }
    const sealed: PairingState["highWater"] = {};
    for (const [installationId, generation] of Object.entries(highWater)) {
      sealed[await installationDigest(installationId)] = generation;
    }
    await rootTransaction("readwrite", (state) => {
      if (state.format === PAIRING_STORE_FORMAT) return;
      requirePairing(
        state.epoch === epoch && state.pin?.pairingId === pin?.pairingId,
        "pairing_state_refused",
      );
      Object.assign(state, { format: PAIRING_STORE_FORMAT, pending: null, pin: sealedPin, highWater: sealed });
    });
  }
  async function identity() {
    const state = await read(),
      jwk = await crypto.subtle.exportKey("jwk", state.identity.publicKey),
      ownJwk = publicJwk({ crv: jwk.crv, kty: jwk.kty, x: jwk.x, y: jwk.y });
    return {
      publicJwk: ownJwk,
      thumbprint: await thumbprint(ownJwk),
      privateKey: state.identity.privateKey,
    };
  }
  function now() {
    const n = clock();
    requirePairing(Number.isSafeInteger(n) && n >= 0);
    return n;
  }

  /** Start a pairing attempt with a fresh Noise key and nonce; returns pair.request. */
  async function begin({ agentInstallationId, generateNoiseKeypair, deadline, signal }: Controls & {
    agentInstallationId: string;
    generateNoiseKeypair: () => PairingKeys | Promise<PairingKeys>;
    deadline: number;
  }) {
    const state = await read(),
      started = now();
    requirePairing(typeof agentInstallationId === "string" && ID.test(agentInstallationId));
    requirePairing(
      Number.isSafeInteger(deadline) &&
        deadline > started &&
        deadline - started <= PAIRING_WINDOW_SECONDS,
    );
    requirePairing(!state.pin, "pairing_state_refused");
    const own = await identity();
    const pair = await generateNoiseKeypair();
    let encrypted, iv;
    try {
      requirePairing(
        pair.privateKey instanceof Uint8Array &&
          pair.privateKey.length === 32 &&
          pair.publicKey instanceof Uint8Array &&
          pair.publicKey.length === 32,
      );
      iv = crypto.getRandomValues(new Uint8Array(12));
      encrypted = await crypto.subtle.encrypt(
        { name: "AES-GCM", iv },
        state.wrapping,
        pair.privateKey,
      );
    } finally {
      pair.privateKey?.fill?.(0);
    }
    const request: PairingMessage<"pair.request"> = {
      type: "pair.request",
      agent_installation_id: agentInstallationId,
      agent_identity_jwk: own.publicJwk,
      agent_noise_key: b64u(pair.publicKey),
      agent_nonce: b64u(crypto.getRandomValues(new Uint8Array(32))),
    };
    const pending = {
      requestId: crypto.randomUUID(),
      epoch: state.epoch,
      started,
      deadline,
      request,
      iv,
      encrypted,
      offer: null,
    };
    await transaction(
      "readwrite",
      (current) => {
        const time = now();
        requirePairing(
          current.epoch === state.epoch && !current.pin && time >= started && time < deadline,
          "pairing_state_refused",
        );
        current.pending = pending;
      },
      signal,
    );
    invalidate();
    return { requestId: pending.requestId, request: structuredClone(request), deadline };
  }

  // Unwrap a Noise key only while its pairing still stands; the caller zeroes it.
  async function unwrapNoiseKey(
    state: PairingState, { iv, encrypted }: Sealed, stands: (after: PairingState) => unknown, signal?: AbortSignal,
  ) {
    let privateKey: Uint8Array;
    try {
      privateKey = new Uint8Array(
        await crypto.subtle.decrypt({ name: "AES-GCM", iv }, state.wrapping, encrypted),
      );
    } catch {
      throw new PairingFailure("pairing_key_refused");
    }
    try {
      const after = await read();
      requirePairing(!signal?.aborted && after.epoch === state.epoch && stands(after), "pairing_state_refused");
    } catch (error) {
      privateKey.fill(0);
      throw error;
    }
    return privateKey;
  }

  /** The pending attempt's Noise key, for its pairing channel. */
  async function channelKey(requestId: string, { signal }: Controls = {}) {
    const state = await read(),
      p = state.pending;
    requirePairing(
      p && p.requestId === requestId && !p.offer && p.epoch === state.epoch && now() < p.deadline,
      "pairing_state_refused",
    );
    return unwrapNoiseKey(state, p, (after) => after.pending?.requestId === requestId, signal);
  }

  /**
   * Verify pair.offer for the pending attempt and record it; returns pair.confirm
   * and the comparison code. The offer must name the key its channel was opened with.
   */
  async function acceptOffer(requestId: string, frame: string | Uint8Array, { trust, detectedAccountId, channelPeerKey, signal }:
    Controls & { trust: GrantTrust; detectedAccountId: string; channelPeerKey: Uint8Array }) {
    const before = await read(),
      p = before.pending;
    requirePairing(
      p && p.requestId === requestId && !p.offer && p.epoch === before.epoch && now() < p.deadline,
      "pairing_state_refused",
    );
    const verified = await verifyOffer(p.request, frame, {
      trust,
      detectedAccountId,
      generationFloor: async (installationId) =>
        generationFloor(before.highWater, await installationDigest(installationId)),
      now: now(),
    });
    requirePairing(sameBytes(verified.brainNoiseKey, channelPeerKey), "pairing_key_refused");
    const agentProof = await signPairingProof(
      { privateKey: before.identity.privateKey },
      verified.pairingDigest,
    );
    const sealed = await sealIdentity(before.wrapping, verified.pairingId, verified.identity);
    await transaction(
      "readwrite",
      (state) => {
        const current = state.pending;
        requirePairing(
          current?.requestId === requestId &&
            !current.offer &&
            current.epoch === state.epoch &&
            state.epoch === before.epoch &&
            !state.pin &&
            now() < current.deadline,
          "pairing_state_refused",
        );
        current.offer = {
          pairingId: verified.pairingId,
          generation: verified.generation,
          ...sealed,
          brainNoiseKey: b64u(verified.brainNoiseKey),
          pairingDigest: verified.pairingDigest.slice(),
          grantDigest: verified.grantDigest.slice(),
          comparisonCode: verified.comparisonCode,
        };
      },
      signal,
    );
    return {
      confirm: { type: "pair.confirm", pairing_id: verified.pairingId, agent_proof: agentProof },
      comparisonCode: verified.comparisonCode,
    };
  }

  /**
   * Key material for one KK session: the pin, or with requestId the verified
   * pending pairing, whose session commits the pin.
   */
  async function sessionMaterial({ accountId, requestId, signal }:
    Controls & { accountId: string; requestId?: string | undefined }) {
    requirePairing(!signal?.aborted);
    const state = await read(),
      p = state.pending;
    let source: StoredOffer & Sealed & { commit: CommitToken | null };
    if (requestId !== undefined) {
      requirePairing(
        p?.offer && p.requestId === requestId && p.epoch === state.epoch && now() < p.deadline,
        "pairing_state_refused",
      );
      source = { ...p.offer, iv: p.iv, encrypted: p.encrypted, commit: { requestId, epoch: state.epoch } };
    } else {
      requirePairing(state.pin, "pairing_state_refused");
      source = { ...state.pin, commit: null };
    }
    const identity = await openIdentity(state.wrapping, source);
    requirePairing(identity.creator_account_id === accountId, "pairing_account_refused");
    const privateKey = await unwrapNoiseKey(state, { iv: source.iv, encrypted: source.encrypted }, (after) =>
      requestId !== undefined
        ? after.pending?.requestId === requestId && after.pending.offer
        : after.pin?.pairingId === source.pairingId && after.pin.generation === source.generation, signal);
    return {
      privateKey,
      peerKey: key32(source.brainNoiseKey),
      pairingDigest: new Uint8Array(source.pairingDigest),
      identity,
      pairingId: source.pairingId,
      generation: source.generation,
      commit: source.commit,
    };
  }

  /** Commit the pending pairing as the pin after its first session authorizes. */
  async function commit(token: CommitToken, signal?: AbortSignal, controls: Pick<Controls, "assertCurrent"> = {}) {
    await transaction(
      "readwrite",
      (state) => {
        controls.assertCurrent?.();
        const p = state.pending;
        requirePairing(
          token &&
            p?.offer &&
            p.requestId === token.requestId &&
            p.epoch === token.epoch &&
            state.epoch === token.epoch &&
            !state.pin &&
            now() < p.deadline,
          "pairing_state_refused",
        );
        const { generation, installationDigest: installation } = p.offer;
        requirePairing(
          generation > generationFloor(state.highWater, installation),
          "pairing_generation_refused",
        );
        state.pin = {
          ...p.offer,
          agentInstallationId: p.request.agent_installation_id,
          iv: p.iv,
          encrypted: p.encrypted,
          committedAt: now(),
        };
        state.highWater[installation] = generation;
        state.pending = null;
      },
      signal,
    );
  }

  /** Drop the pending attempt; the pin, if any, is unchanged. */
  async function cancel() {
    await transaction("readwrite", (state) => {
      if (state.pending) invalidate();
      state.pending = null;
    });
  }

  /** Forget the companion: pin and pending state go, the high-water stays. */
  const replacementToken = (state: PairingState) => state.pin ? JSON.stringify([state.epoch, state.pin.pairingId]) : null;
  async function savedPairing() { return replacementToken(await read()); }
  async function forget({ expectedToken, signal, assertCurrent }: Controls & { expectedToken?: string } = {}) {
    await transaction("readwrite", (state) => {
      assertCurrent?.();
      requirePairing(expectedToken === undefined || expectedToken !== null && replacementToken(state) === expectedToken,
        "pairing_state_refused");
      invalidate();
      requirePairing(Number.isSafeInteger(state.epoch + 1));
      state.epoch++;
      state.pending = null;
      state.pin = null;
    }, signal);
  }

  async function status() {
    const state = await read();
    return { paired: Boolean(state.pin), pending: Boolean(state.pending), highWater: { ...state.highWater } };
  }

  /** The saved pairing's account, for the control connection that reads no page. */
  async function savedAccount() {
    const { pin, wrapping } = await read();
    return pin ? (await openIdentity(wrapping, pin)).creator_account_id : null;
  }

  return Object.freeze({
    identity: payloadFree(identity),
    begin: payloadFree(begin),
    channelKey: payloadFree(channelKey),
    acceptOffer: payloadFree(acceptOffer),
    sessionMaterial: payloadFree(sessionMaterial),
    commit: payloadFree(commit),
    cancel: payloadFree(cancel),
    forget: payloadFree(forget),
    savedPairing: payloadFree(savedPairing),
    status: payloadFree(status),
    savedAccount: payloadFree(savedAccount),
    onInvalidate(close: () => void) {
      listeners.add(close);
      return () => listeners.delete(close);
    },
    close() {
      invalidate();
      db.close();
    },
  });
}

function payloadFree<Args extends unknown[], Result>(operation: (...args: Args) => Promise<Result>) {
  return async (...args: Args) => {
    try {
      return await operation(...args);
    } catch (error) {
      throw error instanceof PairingFailure ? error : new PairingFailure("pairing_storage_refused");
    }
  };
}
export const openPairingStore = payloadFree(openPairingStoreImpl);
