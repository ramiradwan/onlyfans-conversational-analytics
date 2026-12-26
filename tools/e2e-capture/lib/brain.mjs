import { spawn } from 'node:child_process';
import { randomBytes } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { request as httpRequest } from 'node:http';
import net from 'node:net';
import path from 'node:path';

import { readCatchupEvents } from './catchup-diagnostics.mjs';
import { PRODUCT_ROOT, pythonExecutable } from './paths.mjs';
import { createOutputCollector, createSessionFailureCollector } from './stable-connection-diagnostic.mjs';
import { createStartupObservations } from './startup-diagnostics.mjs';

const BRAIN_HOST = '127.0.0.1';
export const BRAIN_PORT = 17_871;
export const BRAIN_ORIGIN = `http://bridge.localhost:${BRAIN_PORT}`;
export const BRAIN_LOOPBACK_URL = `http://${BRAIN_HOST}:${BRAIN_PORT}`;
export const BRAIN_HTTP_URL = BRAIN_ORIGIN;

// Only for tests that wait for a heartbeat or a lost connection. Every other test
// runs with the program's own values, because a late heartbeat reopens the message gap.
export const SHORT_AGENT_LEASE = Object.freeze({
  AGENT_HEARTBEAT_INTERVAL_SECONDS: '1', AGENT_LEASE_TIMEOUT_SECONDS: '3',
});

// Node forwards intercepted requests outside the browser's resolver.
export async function fetchBridgeRoute(route) {
  const request = route.request();
  const url = new URL(request.url());
  if (url.origin !== BRAIN_ORIGIN) throw new Error('Unexpected app route');
  const headers = await request.allHeaders();
  return route.fetch({
    url: BRAIN_LOOPBACK_URL + url.pathname + url.search,
    headers: { origin: BRAIN_ORIGIN, ...headers, host: url.host },
    maxRedirects: 0, maxRetries: 0, timeout: 12_000,
  });
}

const E2E_BRAIN_ENTRY = path.join(
  PRODUCT_ROOT,
  'tools',
  'e2e-capture',
  'helpers',
  'brain_entry.py',
);
const TEXT_ANALYSIS_FIXTURES = new Set(['joint', 'split-partial', 'empty', 'saved-only']);
const FIXTURE_SHUTDOWN_PHASES = new Set(['command_seen', 'control_validated', 'control_rejected',
  'server_shutdown_entered', 'application_shutdown_entered', 'application_shutdown_returned',
  'server_returned', 'owner_close_returned', 'fixture_coroutine_returning', 'event_loop_returned',
  'server_tasks_wait_entered', 'server_waiting_connections', 'server_waiting_tasks',
  'server_listener_wait_entered', 'server_listener_wait_returned', 'server_tasks_wait_returned']);

function bootstrapConfigRevision() {
  const source = readFileSync(
    path.join(PRODUCT_ROOT, 'app', 'services', 'agent_configuration.py'),
    'utf8',
  );
  const match = /^BOOTSTRAP_CONFIG_REVISION = "([^"]+)"$/m.exec(source);
  if (match === null) {
    throw new Error('Unable to read BOOTSTRAP_CONFIG_REVISION from the Brain source.');
  }
  return match[1];
}

// Read from the service rather than restated here, so the revision this suite
// waits for cannot drift from the one the service publishes.
export const BOOTSTRAP_CONFIG_REVISION = bootstrapConfigRevision();

function delay(milliseconds) {
  return new Promise((resolve) => setTimeout(resolve, milliseconds));
}

function portAcceptsConnections(port) {
  return new Promise((resolve) => {
    const socket = net.createConnection({ host: BRAIN_HOST, port });
    socket.once('connect', () => {
      socket.destroy();
      resolve(true);
    });
    socket.once('error', () => resolve(false));
    socket.setTimeout(500, () => {
      socket.destroy();
      resolve(false);
    });
  });
}

export function brainHealthIsReady(observe, requestFactory = httpRequest, timeoutMs = 500) {
  return new Promise((resolve) => {
    const budget = Number.isFinite(timeoutMs) ? Math.max(0, Math.min(500, timeoutMs)) : 500;
    let finished = false, request;
    const stop = () => { try { request?.destroy(); } catch {} };
    const complete = (ready, outcome, status = null) => {
      if (finished) return;
      finished = true; clearTimeout(deadline);
      stop();
      try { observe(outcome, status); } catch {}
      resolve(ready);
    };
    // Socket activity must not extend the original request budget.
    const deadline = setTimeout(() => complete(false, 'timeout'), budget);
    try {
      request = requestFactory({
        host: BRAIN_HOST,
        port: BRAIN_PORT,
        path: '/health',
        method: 'GET',
        headers: { Host: new URL(BRAIN_ORIGIN).host },
      }, (response) => {
        try {
          response.on('error', () => {});
          if (finished) { response.destroy?.(); return; }
          const rawStatus = response.statusCode;
          const status = Number.isSafeInteger(rawStatus) && rawStatus >= 100 && rawStatus <= 599 ? rawStatus : null;
          const ready = status !== null && status >= 200 && status < 300;
          complete(ready, status === null ? 'unavailable' : ready ? 'ready' : 'non_2xx', status);
        } catch { complete(false, 'unavailable'); }
      });
      request.once('error', error => {
        let outcome = 'connection_error';
        try { if (error?.code === 'ECONNREFUSED') outcome = 'connection_refused'; } catch {}
        complete(false, outcome);
      });
      if (finished) { stop(); return; }
      request.setTimeout(budget, () => complete(false, 'timeout'));
      request.end();
    } catch { complete(false, 'unavailable'); }
  });
}

async function waitForExit(child, timeoutMs) {
  if (child.exitCode !== null || child.signalCode !== null) return true;
  return Promise.race([
    new Promise((resolve) => child.once('exit', () => resolve(true))),
    delay(timeoutMs).then(() => false),
  ]);
}

function fixtureShutdownFailure(output) {
  const keys = ['owner_drained', 'reader_alive', 'runtime_drained', 'schema', 'stop_valid'];
  let failure = null;
  for (const raw of output.split('\n')) {
    const line = raw.replace(/\r$/, '');
    if (line.length > 256 || !line.startsWith('{"schema":"browser-fixture-shutdown-failure.v1",')) continue;
    try {
      const value = JSON.parse(line);
      if (value !== null && typeof value === 'object' && !Array.isArray(value)
          && Object.keys(value).sort().join(',') === keys.join(',')
          && value.schema === 'browser-fixture-shutdown-failure.v1'
          && keys.filter(key => key !== 'schema').every(key => typeof value[key] === 'boolean')) {
        failure = value;
      }
    } catch { /* Unrecognized output is not diagnostic evidence. */ }
  }
  return failure;
}

export function lastFixtureShutdownPhase(output) {
  if (typeof output !== 'string') return null;
  let tail = output.slice(-65_536);
  if (tail.length !== output.length) {
    const end = tail.indexOf('\n');
    if (end === -1) return null;
    tail = tail.slice(end + 1);
  }
  let phase = null;
  for (const raw of tail.split('\n')) {
    const line = raw.replace(/\r$/, '');
    if (line.length > 256 || !line.startsWith('{"schema":"browser-fixture-shutdown-phase.v1",')) continue;
    try {
      const value = JSON.parse(line);
      if (value !== null && typeof value === 'object' && !Array.isArray(value)
          && Object.keys(value).sort().join(',') === 'phase,schema'
          && value.schema === 'browser-fixture-shutdown-phase.v1'
          && FIXTURE_SHUTDOWN_PHASES.has(value.phase)
          && line === JSON.stringify({ schema: value.schema, phase: value.phase })) phase = value.phase;
    } catch { /* Only a complete closed phase record is evidence. */ }
  }
  return phase;
}

export function lastFixtureListenerResidual(output) {
  if (typeof output !== 'string') return null;
  let tail = output.slice(-65_536);
  if (tail.length !== output.length) {
    const end = tail.indexOf('\n');
    if (end === -1) return null;
    tail = tail.slice(end + 1);
  }
  const counts = ['transports', 'closing', 'pending_write', 'buffered', 'closed_socket', 'called_connection_lost'];
  const keys = ['schema', ...counts].sort().join(',');
  let residual = null;
  for (const raw of tail.split('\n')) {
    const line = raw.replace(/\r$/, '');
    if (line.length > 512 || !line.startsWith('{"schema":"browser-fixture-listener-residual.v1",')) continue;
    try {
      const value = JSON.parse(line);
      if (value === null || typeof value !== 'object' || Array.isArray(value)
          || Object.keys(value).sort().join(',') !== keys
          || value.schema !== 'browser-fixture-listener-residual.v1'
          || !counts.every(key => value[key] === null
            || (Number.isSafeInteger(value[key]) && value[key] >= 0 && value[key] <= 4096))
          || counts.slice(1).some(key => value[key] !== null
            && (value.transports === null || value[key] > value.transports))) continue;
      const canonical = { schema: value.schema };
      for (const key of counts) canonical[key] = value[key];
      if (line === JSON.stringify(canonical)) residual = canonical;
    } catch { /* Only closed counts are retained. */ }
  }
  return residual;
}

export function fixtureProactorCallbackFailure(output) {
  if (typeof output !== 'string') return null;
  let tail = output.slice(-65_536);
  if (tail.length !== output.length) {
    const end = tail.indexOf('\n');
    if (end === -1) return null;
    tail = tail.slice(end + 1);
  }
  if (!tail.endsWith('\n')) return null;
  const lines = tail.slice(0, -1).split('\n').map(line => line.replace(/\r$/, ''));
  if (lines.length > 1024) return null;
  const callbacks = '_ProactorBasePipeTransport\\._call_connection_lost|_ProactorBaseWritePipeTransport\\._loop_writing';
  const prefix = new RegExp(`^(?:ERROR:asyncio:)?Exception in callback (${callbacks})\\(`);
  const headers = lines.flatMap((line, index) => prefix.test(line) ? [index] : []);
  if (headers.length !== 1) return null;
  const start = headers[0];
  const block = lines.slice(start, start + 64);
  if (block.some(line => line.length > 2048) || block.join('\n').length > 16_384) return null;
  const header = new RegExp(`^(?:ERROR:asyncio:)?Exception in callback (${callbacks})\\(.*\\)(?: at [^\\r\\n]+[\\\\/]proactor_events\\.py:[1-9][0-9]{0,5})?$`).exec(block[0]);
  if (header === null || !block[1]?.startsWith(`handle: <Handle ${header[1]}(`)
      || !block[1].endsWith('>') || block[2] !== 'Traceback (most recent call last):') return null;
  const method = header[1].split('.').at(-1);
  const sites = method === '_call_connection_lost'
    ? new Map([['self._sock.shutdown(socket.SHUT_RDWR)', 'socket_shutdown'], ['self._sock.close()', 'socket_close']])
    : new Map([['f.result()', 'write_result']]);
  let position = 3, frames = 0, site = null, siteFrame = 0;
  while (position < block.length) {
    const frame = /^  File "[^"\r\n]+[\\/]([^\\/"\r\n]+)", line [1-9][0-9]{0,5}, in ([A-Za-z_][A-Za-z_0-9.]*)$/.exec(block[position]);
    if (frame === null) break;
    if (++frames > 16 || !block[position + 1]?.startsWith('    ')) return null;
    const source = block[position + 1].slice(4);
    if (frames === 1 && (frame[1] !== 'events.py' || frame[2] !== '_run'
        || source !== 'self._context.run(self._callback, *self._args)')) return null;
    if (frame[1] === 'proactor_events.py') {
      if (frame[2] !== method || !sites.has(source) || site !== null) return null;
      site = sites.get(source);
      siteFrame = frames;
    }
    position += 2;
    if (/^    [ ~^]*[~^][ ~^]*$/.test(block[position] ?? '')) position++;
  }
  if (frames < 2 || site === null || (site !== 'write_result' && siteFrame !== frames)) return null;
  const exception = /^(OSError|ConnectionResetError|ConnectionAbortedError|BrokenPipeError|PermissionError|TimeoutError|ValueError|RuntimeError|AssertionError|KeyError|asyncio\.exceptions\.CancelledError)(?:: (.*))?$/.exec(block[position] ?? '');
  if (exception === null) return null;
  const following = block.slice(position + 1);
  if (following.some(line => line === 'Traceback (most recent call last):'
      || line === 'During handling of the above exception, another exception occurred:'
      || line === 'The above exception was the direct cause of the following exception:')) return null;
  let errno = null, winerror = null;
  const message = exception[2] ?? '';
  if (message.startsWith('[')) {
    const code = /^\[(Errno|WinError) ([0-9]{1,10})\](?: .*)?$/.exec(message);
    if (code === null || Number(code[2]) > 2_147_483_647) return null;
    if (code[1] === 'Errno') errno = Number(code[2]);
    else winerror = Number(code[2]);
  } else if (/\[(?:Errno|WinError)\b/.test(message)) return null;
  return { site, kind: exception[1].replace('asyncio.exceptions.', ''), errno, winerror };
}

export function fixtureLoopExceptions(output) {
  if (typeof output !== 'string') return [];
  let tail = output.slice(-65_536);
  if (tail.length !== output.length) {
    const end = tail.indexOf('\n');
    if (end === -1) return [];
    tail = tail.slice(end + 1);
  }
  const kinds = new Set(['OSError', 'ConnectionResetError', 'ConnectionAbortedError', 'BrokenPipeError',
    'PermissionError', 'TimeoutError', 'ValueError', 'RuntimeError', 'AssertionError', 'KeyError',
    'AttributeError', 'TypeError', 'CancelledError', 'InvalidStateError']);
  const records = [];
  for (const raw of tail.split('\n')) {
    const line = raw.replace(/\r$/, '');
    if (line.length > 512 || !line.startsWith('{"schema":"browser-fixture-loop-exception.v1",')) continue;
    try {
      const value = JSON.parse(line);
      if (value === null || typeof value !== 'object' || Array.isArray(value)
          || Object.keys(value).sort().join(',') !== 'callback,errno,kind,line_offset,schema,winerror'
          || value.schema !== 'browser-fixture-loop-exception.v1'
          || !['errno', 'winerror'].every(key => value[key] === null
            || (Number.isSafeInteger(value[key]) && value[key] >= 0 && value[key] <= 2_147_483_647))) continue;
      if (value.callback === 'other') {
        if (value.kind !== 'other' || value.line_offset !== null || value.errno !== null || value.winerror !== null) continue;
      } else if (!['connection_lost', 'write', 'read'].includes(value.callback) || !kinds.has(value.kind)
          || !Number.isSafeInteger(value.line_offset) || value.line_offset < 0 || value.line_offset > 512) continue;
      const canonical = { schema: value.schema, callback: value.callback, kind: value.kind,
        line_offset: value.line_offset, errno: value.errno, winerror: value.winerror };
      if (line === JSON.stringify(canonical)) records.push(canonical);
      if (records.length > 4) return [];
    } catch { /* Only complete closed exception records are retained. */ }
  }
  return records;
}

export class BrainProcess {
  constructor({
    authDatabasePath,
    canonicalDatabasePath,
    extensionId,
    projectionDatabasePath,
    // Values a provisioned installation already decided. They replace the
    // harness defaults below so the runtime boots on the configuration
    // provisioning wrote rather than on one this class invents.
    environmentOverrides = {},
    textAnalysisFixture = null,
  }) {
    if (textAnalysisFixture !== null && !TEXT_ANALYSIS_FIXTURES.has(textAnalysisFixture)) {
      throw new Error('Unknown text analysis fixture.');
    }
    Object.defineProperty(this, 'textAnalysisFixture', { value: textAnalysisFixture });
    this.authDatabasePath = authDatabasePath;
    this.canonicalDatabasePath = canonicalDatabasePath;
    this.extensionId = extensionId;
    this.localSessionBootstrapToken = environmentOverrides.LOCAL_SESSION_BOOTSTRAP_TOKEN
      ?? randomBytes(32).toString('base64url');
    this.localPrincipalId = environmentOverrides.LOCAL_PRINCIPAL_ID ?? 'e2e-local-principal';
    this.projectionDatabasePath = projectionDatabasePath;
    this.environmentOverrides = environmentOverrides;
    this.child = null;
    this.output = [];
    this.failureCollector = createSessionFailureCollector();
    this.catchupCollector = createOutputCollector(readCatchupEvents, 40);
  }

  processEnvironment() {
    return {
      ...process.env,
      PYTHONUNBUFFERED: '1',
      // The proof reader also uses test mode for key derivation.
      ENVIRONMENT: 'test',
      BROADCAST_URL: 'memory://',
      AUTH_DATABASE_PATH: this.authDatabasePath,
      BRIDGE_ORIGIN: BRAIN_ORIGIN,
      CANONICAL_PERSISTENCE_BACKEND: 'sqlite',
      CANONICAL_DATABASE_PATH: this.canonicalDatabasePath,
      PROJECTION_DATABASE_PATH: this.projectionDatabasePath,
      EXTENSION_ID: this.extensionId,
      WEBSOCKET_AUTH_MODE: 'local_session',
      WEBSOCKET_BIND_HOST: BRAIN_HOST,
      LOCAL_SESSION_BOOTSTRAP_TOKEN: this.localSessionBootstrapToken,
      LOCAL_PRINCIPAL_ID: this.localPrincipalId,
      LOCAL_BRIDGE_ROLE: 'creator',
      ...(this.textAnalysisFixture === null ? {} : { IDENTITY_BINDING_SOURCE: 'verified_grants' }),
      ...this.environmentOverrides,
      ANALYTICS_PROJECTION_DATABASE_PATH: path.join(
        path.dirname(this.authDatabasePath), 'analytics-projections.sqlite3',
      ),
    };
  }

  async start() {
    if (this.child !== null) throw new Error('Brain is already running.');
    if (await portAcceptsConnections(BRAIN_PORT)) {
      throw new Error(`Port ${BRAIN_PORT} is already in use; refusing to reuse or stop another process.`);
    }

    const startup = createStartupObservations('brain');
    const child = spawn(
      pythonExecutable(),
      [E2E_BRAIN_ENTRY, ...(this.textAnalysisFixture === null ? []
        : ['--text-analysis-fixture', this.textAnalysisFixture])],
      {
        cwd: PRODUCT_ROOT,
        env: this.processEnvironment(),
        stdio: [this.textAnalysisFixture === null ? 'ignore' : 'pipe', 'pipe', 'pipe'],
        windowsHide: true,
      },
    );
    startup.bind(child);
    this.child = child;
    const remember = chunk => this.rememberOutput(chunk);
    child.stdout.on('data', remember);
    child.stderr.on('data', chunk => this.rememberOutput(chunk, false));

    const deadline = Date.now() + 20_000;
    while (Date.now() < deadline) {
      if (child.exitCode !== null) {
        this.child = null;
        throw new Error(`Brain startup failed: ${JSON.stringify(startup.snapshot('startup_exit'))}`);
      }
      if (await brainHealthIsReady(startup.health)) return;
      await delay(100);
    }
    try {
      await this.stop();
    } catch (error) {
      if (this.textAnalysisFixture === null) throw error;
      throw new Error(`Brain startup failed: ${JSON.stringify(startup.snapshot('unhealthy'))}`, { cause: error });
    }
    throw new Error(`Brain startup failed: ${JSON.stringify(startup.snapshot('unhealthy'))}`);
  }

  async stop() {
    const child = this.child;
    if (child === null) return;
    if (this.textAnalysisFixture !== null) return this.stopTextAnalysisFixture(child);
    this.child = null;
    if (child.exitCode === null && child.signalCode === null) child.kill('SIGTERM');
    if (!(await waitForExit(child, 8_000))) {
      child.kill('SIGKILL');
      await waitForExit(child, 3_000);
    }
    const deadline = Date.now() + 5_000;
    while (Date.now() < deadline && await portAcceptsConnections(BRAIN_PORT)) {
      await delay(100);
    }
    if (await portAcceptsConnections(BRAIN_PORT)) {
      throw new Error(`Tracked Brain process stopped but port ${BRAIN_PORT} remains occupied.`);
    }
  }

  async stopTextAnalysisFixture(child) {
    const started = Date.now();
    let graceful = child.exitCode === null && child.signalCode === null
      && Boolean(child.stdin?.writable) && !child.stdin.destroyed;
    const controlEligible = graceful;
    let controlError = 'none';
    if (graceful) {
      child.stdin.once('error', error => {
        graceful = false;
        const code = error?.code;
        controlError = ['EPIPE', 'ECONNRESET', 'ERR_STREAM_DESTROYED', 'ERR_STREAM_WRITE_AFTER_END'].includes(code)
          ? code : 'other';
      });
      child.stdin.end('stop\n');
    }
    let exited = await waitForExit(child, 8_000);
    const timedOut = !exited;
    if (!exited) {
      graceful = false;
      child.kill('SIGKILL');
      exited = await waitForExit(child, 3_000);
    }
    const deadline = Date.now() + 5_000;
    while (Date.now() < deadline && await portAcceptsConnections(BRAIN_PORT)) {
      await delay(100);
    }
    const occupied = await portAcceptsConnections(BRAIN_PORT);
    if (exited && !occupied) this.child = null;
    if (!exited || occupied || !graceful || child.exitCode !== 0 || child.signalCode !== null) {
      const code = child.exitCode, signal = child.signalCode;
      const failure = {
        schema: 'browser-fixture-owned-shutdown-failure.v1',
        elapsed_ms: Math.min(1_000_000, Math.max(0, Date.now() - started)),
        timed_out: timedOut, exited, occupied, control_eligible: controlEligible, graceful,
        exit_code: Number.isSafeInteger(code) && code >= -2_147_483_648 && code <= 4_294_967_295 ? code : null,
        signal: signal === null ? null
          : ['SIGTERM', 'SIGKILL', 'SIGINT', 'SIGBREAK', 'SIGHUP', 'SIGABRT'].includes(signal) ? signal : 'other',
        control_error: controlError,
        child_failure: fixtureShutdownFailure(this.recentOutput()),
        last_phase: lastFixtureShutdownPhase(this.output.join('')),
        listener_residual: lastFixtureListenerResidual(this.output.join('')),
        callback_failure: fixtureProactorCallbackFailure(this.output.join('')),
        loop_exceptions: fixtureLoopExceptions(this.output.join('')),
      };
      throw new Error(`Text analysis fixture did not complete its owned shutdown. ${JSON.stringify(failure)}`);
    }
  }

  recentOutput() {
    return this.output.join('').trim();
  }

  rememberOutput(chunk, sessionOutput = true) {
    this.output.push(String(chunk));
    if (this.output.length > 80) this.output.splice(0, this.output.length - 80);
    if (sessionOutput) {
      this.failureCollector.append(chunk);
      this.catchupCollector.append(chunk);
    }
  }

  sessionFailures() {
    return this.failureCollector.snapshot();
  }

  catchupEvents() {
    return this.catchupCollector.snapshot();
  }

  async failureObservation(timeoutMs = 500, requestFactory = httpRequest) {
    let health = { outcome: 'unavailable', status: null };
    await brainHealthIsReady((outcome, status) => { health = { outcome, status }; }, requestFactory, timeoutMs);
    const child = this.child;
    const code = child?.exitCode, signal = child?.signalCode;
    return { child: {
      state: child == null ? 'unavailable' : code === null && signal === null ? 'exit_not_observed'
        : Number.isSafeInteger(code) || typeof signal === 'string' ? 'exit_observed' : 'unavailable',
      exit_code: Number.isSafeInteger(code) && code >= -2_147_483_648 && code <= 4_294_967_295 ? code : null,
      signal: signal == null ? null
        : ['SIGTERM', 'SIGKILL', 'SIGINT', 'SIGBREAK', 'SIGHUP', 'SIGABRT'].includes(signal) ? signal : 'other',
    }, health };
  }
}
