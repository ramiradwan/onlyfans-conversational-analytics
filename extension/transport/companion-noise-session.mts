import type { SnowSession as PackagedSession } from "../vendor/companion-snow/ofca_snow_wasm.js";
import type { GrantTrust } from "./grant-verifier.mts";
import {
  type PairingIdentity,
  PairingFailure,
  requirePairing,
  sessionPrologue,
  verifySessionAuthorization,
} from "./pairing-contract.mts";

interface CommitToken { requestId: string; epoch: number }
interface SessionSource {
  onInvalidate(close: () => void): () => void;
  sessionMaterial(options: { accountId: string; requestId?: string | undefined; signal: AbortSignal }): Promise<{
    privateKey: Uint8Array;
    peerKey: Uint8Array;
    pairingDigest: Uint8Array;
    pairingId: string;
    identity: PairingIdentity;
    commit: CommitToken | null;
  }>;
  commit(token: CommitToken, signal: AbortSignal, controls: { assertCurrent: () => void }): Promise<void>;
}
export interface SessionOptions {
  store: SessionSource;
  SnowSession: typeof PackagedSession;
  accountId: string;
  requestId?: string | undefined;
  trust: GrantTrust;
  signal?: AbortSignal | undefined;
  maxActiveSessionSeconds?: number;
  clock?: (() => number) | undefined;
  monotonic?: () => number;
  schedule?: (run: () => void, delay: number) => number;
  unschedule?: (timer?: number) => void;
  onClose?: () => void;
}

type SessionState = "handshake" | "confirming" | "authorizing" | "verifying" | "ready" | "closed";

const enc = new TextEncoder(),
  MAX_FRAME = 4096,
  MAX_AUTHORIZATION_FRAME = 36864,
  MAX_RECORDS = 1048576;
const ready = enc.encode("client-ready"),
  peerReady = enc.encode("server-ready");

// Agent-only record adapter. The composition layer supplies a packaged Snow
// constructor, the pairing store, the packaged grant trust set, and the socket.
// With requestId the session runs on a verified pending pairing and commits
// its pin once the session authorization verifies.
export async function createCompanionSession({
  store,
  SnowSession,
  accountId,
  requestId,
  trust,
  signal: externalSignal,
  maxActiveSessionSeconds = 900,
  clock = () => Date.now() / 1000,
  monotonic = () => performance.now() / 1000,
  schedule = setTimeout,
  unschedule = clearTimeout,
  onClose = () => {},
}: SessionOptions) {
  const lifecycle = new AbortController();
  const signal = externalSignal ? AbortSignal.any([externalSignal, lifecycle.signal]) : lifecycle.signal;
  requirePairing(
    Number.isSafeInteger(maxActiveSessionSeconds) &&
      maxActiveSessionSeconds > 0 &&
      maxActiveSessionSeconds <= 900,
  );
  let state: SessionState = "handshake",
    inner: PackagedSession | null = null,
    timer: number | undefined,
    count = 0,
    sent = false;
  const start = clock(),
    monoStart = monotonic();
  requirePairing(Number.isFinite(start) && Number.isFinite(monoStart));
  let deadline = start + maxActiveSessionSeconds,
    phaseDeadline = monoStart + 2,
    lastWall = start,
    lastMono = monoStart;
  function failure(code: string): never {
    close();
    throw new PairingFailure(code);
  }
  const abort = () => close();
  function close() {
    if (state === "closed") return;
    state = "closed";
    lifecycle.abort();
    unschedule(timer);
    unsubscribe?.();
    signal?.removeEventListener("abort", abort);
    try {
      inner?.close();
    } catch {
    } finally {
      try {
        inner?.free();
      } catch {}
      inner = null;
      onClose();
    }
  }
  function isClosed() { return state === "closed"; }
  function session() {
    if (!inner) failure("session_state_refused");
    return inner;
  }
  function check(expected: SessionState) {
    const wall = clock(),
      mono = monotonic();
    if (
      state === "closed" ||
      signal?.aborted ||
      !Number.isFinite(wall) ||
      !Number.isFinite(mono) ||
      wall < lastWall ||
      mono < lastMono ||
      wall >= deadline ||
      mono >= phaseDeadline
    )
      failure("session_expired");
    lastWall = wall;
    lastMono = mono;
    if (state !== expected) failure("session_state_refused");
  }
  function guarded<T>(fn: () => T) {
    try {
      return fn();
    } catch {
      return failure("session_authentication_failed");
    }
  }
  function frame(value: unknown, limit = MAX_FRAME) {
    if (!(value instanceof Uint8Array) || value.length < 1 || value.length > limit)
      failure("session_frame_refused");
    return value;
  }
  function arm() {
    unschedule(timer);
    timer = schedule(
      close,
      Math.max(
        0,
        Math.min(deadline - clock(), phaseDeadline - monotonic()) * 1000,
      ),
    );
  }
  const unsubscribe = store.onInvalidate(close);
  arm();
  let material;
  try {
    material = await store.sessionMaterial({ accountId, requestId, signal });
  } catch {
    close();
    throw new PairingFailure("session_initialization_refused");
  }
  const { identity, commit } = material;
  try {
    requirePairing(!isClosed() && !signal?.aborted && trust);
    requirePairing(clock() < deadline && monotonic() < phaseDeadline);
    inner = new SnowSession(
      true,
      material.privateKey,
      material.peerKey,
      sessionPrologue(material.pairingDigest),
    );
  } catch {
    close();
    throw new PairingFailure("session_initialization_refused");
  } finally {
    material.privateKey.fill(0);
  }
  signal?.addEventListener("abort", abort, { once: true });
  arm();
  return Object.freeze({
    pairingId: material.pairingId,
    get state() {
      return state;
    },
    close,
    writeHandshake() {
      check("handshake");
      if (sent) failure("session_state_refused");
      sent = true;
      return frame(guarded(() => session().write_handshake()));
    },
    readHandshake(value: unknown) {
      check("handshake");
      if (!sent) failure("session_state_refused");
      guarded(() => session().read_handshake(frame(value)));
      if (!session().handshake_finished()) failure("session_authentication_failed");
      guarded(() => session().enter_transport());
      state = "confirming";
      sent = false;
    },
    writeConfirmation() {
      check("confirming");
      if (sent) failure("session_state_refused");
      sent = true;
      const record = new Uint8Array(ready.length + 1);
      record.set(ready, 1);
      return frame(guarded(() => session().encrypt_transport(record)));
    },
    readConfirmation(value: unknown) {
      check("confirming");
      if (!sent) failure("session_state_refused");
      const plain = guarded(() => session().decrypt_transport(frame(value)));
      if (
        plain.length !== peerReady.length + 1 ||
        plain[0] !== 0 ||
        !peerReady.every((v, i) => plain[i + 1] === v)
      )
        failure("session_authentication_failed");
      state = "authorizing";
    },
    // Brain's first application record carries its current grants. No
    // application record is sealed or opened before they verify.
    async authorize(value: unknown) {
      check("authorizing");
      state = "verifying";
      const plain = guarded(() =>
        session().decrypt_transport(frame(value, MAX_AUTHORIZATION_FRAME)),
      );
      if (plain[0] !== 1) failure("session_authentication_failed");
      let notAfter;
      try {
        notAfter = await verifySessionAuthorization(plain.slice(1), identity, {
          trust,
          now: Math.floor(clock()),
        });
      } catch {
        return failure("session_authorization_refused");
      }
      check("verifying");
      deadline = Math.min(deadline, notAfter);
      if (commit) {
        try {
          await store.commit(commit, signal, { assertCurrent: () => check("verifying") });
        } catch {
          return failure("session_commit_refused");
        }
        if (state !== "verifying") failure("session_expired");
      }
      state = "authorizing";
      check("authorizing");
      state = "ready";
      phaseDeadline = monoStart + (deadline - start);
      arm();
      return Object.freeze({ ...identity, notAfter: deadline });
    },
    seal(value: Uint8Array) {
      check("ready");
      if (
        !(value instanceof Uint8Array) ||
        value.length > MAX_FRAME - 17 ||
        ++count > MAX_RECORDS
      )
        failure("session_frame_refused");
      const record = new Uint8Array(value.length + 1);
      record[0] = 1;
      record.set(value, 1);
      return frame(guarded(() => session().encrypt_transport(record)));
    },
    open(value: unknown) {
      check("ready");
      if (++count > MAX_RECORDS) failure("session_frame_refused");
      const plain = guarded(() => session().decrypt_transport(frame(value)));
      if (plain[0] !== 1) failure("session_authentication_failed");
      return plain.slice(1);
    },
  });
}
