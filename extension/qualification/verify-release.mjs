import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { createHash } from 'node:crypto';
import {
  copyFile,
  mkdir,
  mkdtemp,
  readFile,
  readdir,
  rename,
  rm,
  writeFile,
} from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

import { auditReleaseArchive } from './artifact-contract.mjs';
import { extractAuditedArchive } from './archive-entries.mjs';
import { SMOKE_BROWSERS } from './browser-smoke.mjs';
import { recordBrowserResults } from './technical-review.mjs';
import { validateAcceptanceEvidence } from './acceptance-evidence.mjs';

const ROOT = path.dirname(fileURLToPath(import.meta.url));
const EXTENSION_ROOT = path.dirname(ROOT);
const RELEASE_ROOT = path.join(EXTENSION_ROOT, 'dist', 'release');

function argumentValue(name, argv = process.argv.slice(2)) {
  const inline = argv.find((argument) => argument.startsWith(`${name}=`));
  if (inline !== undefined) return inline.slice(name.length + 1);
  const index = argv.indexOf(name);
  return index === -1 ? null : argv[index + 1] ?? null;
}

function sha256(bytes) {
  return createHash('sha256').update(bytes).digest('hex');
}

async function run(executable, args, { cwd = EXTENSION_ROOT, env = process.env, capture = false } = {}) {
  const child = spawn(executable, args, {
    cwd,
    env,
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
  const code = await new Promise((resolve, reject) => {
    child.once('error', reject);
    child.once('close', (value, signal) => {
      if (signal !== null) reject(new Error(`${executable} terminated by ${signal}`));
      else resolve(value ?? 1);
    });
  });
  if (code !== 0) throw new Error(`${executable} exited ${code}${capture ? `: ${stderr}` : ''}`);
  return stdout.trim();
}

async function main() {
  const customerRelease = argumentValue('--customer-release-config');
  const download = argumentValue('--desktop-download-config');
  if (process.argv.includes('--desktop-download-config') && !download) throw Error('Missing desktop download file');
  const downloadArgs = download === null ? [] : ['--desktop-download-config=' + path.resolve(download)];
  const signingRule = argumentValue('--packaged-signing-rule');
  assert.equal(signingRule, null, 'Dynamic release verification rejects raw-rule overrides');
  const legalBindings = argumentValue('--legal-release-bindings');
  const privacyPolicyUrl = argumentValue('--privacy-policy-url');
  const executables = {
    minimum: argumentValue('--chromium-min'),
    current: argumentValue('--chromium-current'),
    edge: argumentValue('--edge'),
  };
  const qualificationReport = argumentValue('--qualification-report');
  const acceptancePath = argumentValue('--acceptance-evidence');
  if (qualificationReport && acceptancePath) throw Error('Internal qualification cannot promote a package');
  if (!customerRelease || !legalBindings || !privacyPolicyUrl || Object.keys(SMOKE_BROWSERS).some(label => !executables[label])) {
    throw new Error(
      'verify:release requires customer release configuration, packaged production signing trust/engine, Legal release bindings, privacy policy URL, Chromium 138 (--chromium-min), current Chromium (--chromium-current), and current Edge (--edge)',
    );
  }
  const npmCli = process.env.npm_execpath;
  if (!npmCli) throw new Error('verify:release must run through npm so the pinned npm CLI is known');

  const candidateRoot = await mkdtemp(path.join(os.tmpdir(), 'ofca-release-'));
  const buildDir = path.join(candidateRoot, 'build');
  const extractedDir = path.join(candidateRoot, 'artifact');
  const review = path.join(candidateRoot, 'technical-review.json');
  const buildArgs = [
    path.join(EXTENSION_ROOT, 'build.mjs'),
    '--package',
    ...downloadArgs,
    ...(qualificationReport ? ['--qualification'] : []),
    `--review-report=${review}`,
    `--customer-release-config=${path.resolve(customerRelease)}`,
    `--outdir=${buildDir}`,
    `--legal-release-bindings=${path.resolve(legalBindings)}`,
    `--privacy-policy-url=${privacyPolicyUrl}`,
  ];
  let completed = false;

  try {
    const sourceRevision = await run('git', ['rev-parse', 'HEAD'], { capture: true });
    assert.equal(await run('git', ['status', '--porcelain', '--untracked-files=no'], { capture: true }), '',
      'release verification requires a clean source revision');
    await run(process.execPath, [npmCli, 'test']);
    await run(process.execPath, [npmCli, 'run', 'check:architecture']);
    await run(process.execPath, buildArgs);

    const archives = (await readdir(buildDir)).filter((name) => name.endsWith('.zip'));
    assert.equal(archives.length, 1, 'release build must produce exactly one shared ZIP');
    const artifact = path.join(buildDir, archives[0]);
    const before = sha256(await readFile(artifact));

    await run(process.execPath, [
      path.join(EXTENSION_ROOT, 'build.mjs'),
      '--audit-package',
      ...downloadArgs,
      `--customer-release-config=${path.resolve(customerRelease)}`,
      `--artifact=${artifact}`,
      `--legal-release-bindings=${path.resolve(legalBindings)}`,
    ]);
    const contract = await auditReleaseArchive({
      artifact,
      legalBindings: path.resolve(legalBindings),
    });
    assert.equal(contract.sha256, before);

    await extractAuditedArchive(await readFile(artifact), extractedDir, contract.archive_files);
    const browsers = {};
    for (const label of Object.keys(SMOKE_BROWSERS)) {
      const reportPath = path.join(candidateRoot, `${label}.json`);
      await run(process.execPath, [npmCli, 'run', 'test:browser:release'], { env: {
        ...process.env,
        ...(qualificationReport ? { OFCA_HEADLESS: '1' } : {}),
        OFCA_ARTIFACT_SHA256: before,
        OFCA_SOURCE_REVISION: sourceRevision,
        EXTENSION_ARTIFACT_DIR: extractedDir,
        OFCA_CHROMIUM: path.resolve(executables[label]),
        OFCA_BROWSER_LABEL: label,
        OFCA_BROWSER_REPORT: reportPath,
        OFCA_BROWSER_OUTPUT: path.join(candidateRoot, `browser-${label}`),
      } });
      browsers[label] = JSON.parse(await readFile(reportPath, 'utf8'));
      assert.equal(browsers[label].result, 'passed');
    }

    await recordBrowserResults({ path: review, artifact, browsers, sourceRevision, extractedDir });
    const after = sha256(await readFile(artifact));
    assert.equal(after, before, 'audited shared ZIP changed during browser qualification');
    assert.equal(await run('git', ['rev-parse', 'HEAD'], { capture: true }), sourceRevision);
    assert.equal(await run('git', ['status', '--porcelain', '--untracked-files=no'], { capture: true }), '');
    if (qualificationReport) {
      await writeFile(path.resolve(qualificationReport), await readFile(review), { flag: 'wx' });
      completed = true;
      process.stdout.write(`Internal qualification passed for ${Object.keys(browsers).join(', ')} (sha256:${before}). No promotion.\n`);
      return;
    }
    if (!acceptancePath) {
      throw new Error(`Browser smoke tests passed for sha256:${before}; promotion requires --acceptance-evidence with all production scenarios. Candidate: ${artifact}`);
    }
    const acceptanceBytes = await readFile(path.resolve(acceptancePath));
    validateAcceptanceEvidence(JSON.parse(acceptanceBytes.toString('utf8')), {
      artifactDigest: before,
      sourceRevision,
      currentMajor: browsers.current.major,
      edgeMajor: browsers.edge.major,
      storeExtensions: JSON.parse(await run(process.env.PYTHON || 'python', [
        '-B', '-c', 'import json; from app.core.trusted_extensions import STORE_EXTENSIONS; print(json.dumps(STORE_EXTENSIONS))',
      ], { cwd: path.dirname(EXTENSION_ROOT), capture: true })),
    });

    await mkdir(RELEASE_ROOT, { recursive: true });
    const promotionDirectory = await mkdtemp(path.join(RELEASE_ROOT, '.candidate-'));
    const releaseDirectory = path.join(RELEASE_ROOT, before);
    const promotedArtifact = path.join(promotionDirectory, path.basename(artifact));
    await copyFile(artifact, promotedArtifact);
    await copyFile(review, path.join(promotionDirectory, 'technical-review.json'));
    assert.equal(sha256(await readFile(promotedArtifact)), before);

    const report = {
      schema: 'ofca-extension-release-verification/v1',
      source_revision: sourceRevision,
      artifact: path.basename(promotedArtifact),
      artifact_sha256: before,
      extension_version: contract.extension_version,
      minimum_chrome_version: contract.minimum_chrome_version,
      build_target: contract.target,
      legal_bindings_digest: contract.legal_bindings_digest,
      unit_tests: 'passed',
      architecture_check: 'passed',
      archive_audit: 'passed',
      browser_smoke_tests: browsers,
      production_acceptance: 'passed',
      acceptance_evidence_sha256: sha256(acceptanceBytes),
    };
    await writeFile(
      path.join(promotionDirectory, 'release-report.json'),
      `${JSON.stringify(report, null, 2)}\n`,
      'utf8',
    );
    await writeFile(path.join(promotionDirectory, 'acceptance-evidence.json'), acceptanceBytes);
    await rename(promotionDirectory, releaseDirectory);
    completed = true;
    process.stdout.write(`Release verification passed: ${releaseDirectory} (sha256:${before})\n`);
  } finally {
    if (completed) await rm(candidateRoot, { force: true, recursive: true });
    else process.stderr.write(`Unpromoted candidate retained for investigation: ${candidateRoot}\n`);
  }
}

await main();
