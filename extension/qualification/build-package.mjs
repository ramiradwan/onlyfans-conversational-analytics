import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { readdir } from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

export const EXTENSION_ROOT = path.dirname(path.dirname(fileURLToPath(import.meta.url)));

/** Settles only after the command has ended, so its files are free even when `signal` stopped it. */
export async function run(executable, args, {
  cwd = EXTENSION_ROOT, env = process.env, capture = false, accept = [0], signal,
} = {}) {
  const child = spawn(executable, args, {
    cwd,
    env,
    signal,
    shell: false,
    windowsHide: true,
    stdio: capture ? ['ignore', 'pipe', 'pipe'] : 'inherit',
  });
  let stdout = '';
  let stderr = '';
  if (capture) {
    child.stdout.on('data', (chunk) => { stdout += chunk.toString(); });
    child.stderr.on('data', (chunk) => { stderr += chunk.toString(); });
  }
  let failure = null;
  child.once('error', (error) => { failure = error; });
  const [code, endedBy] = await new Promise((resolve) => {
    child.once('close', (...result) => resolve(result));
  });
  if (failure !== null) throw failure;
  if (endedBy !== null) throw new Error(`${executable} terminated by ${endedBy}`);
  if (!accept.includes(code)) throw new Error(`${executable} exited ${code}${capture ? `: ${stderr.trim()}` : ''}`);
  return stdout.trim();
}

/** Builds a package with the build.mjs of the given extension folder and returns the path of its ZIP. */
export async function buildPackage(extensionRoot, outdir, args, options) {
  await run(process.execPath, [
    path.join(extensionRoot, 'build.mjs'), '--package', `--outdir=${outdir}`, ...args,
  ], { cwd: extensionRoot, ...options });
  const archives = (await readdir(outdir)).filter((name) => name.endsWith('.zip'));
  assert.equal(archives.length, 1, 'release build must produce exactly one shared ZIP');
  return path.join(outdir, archives[0]);
}
