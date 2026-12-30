import { mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';

import { expect, test } from '@playwright/test';

import { assertActivationRuntimeFlow } from '../../legal-evidence/activation-scenarios.mjs';
import {
  completePreModeLegalActions,
  configureSyntheticLegalBindings,
  enablePreviewAnalytics,
  openSetup,
  upgradePreviewToFull,
} from '../lib/consent-ui.mjs';
import {
  extensionId,
  extensionState,
  extensionWorker,
  launchExtensionBrowser,
} from '../lib/extension-browser.mjs';
import { assertBuiltExtension } from '../lib/paths.mjs';

function modeRecords(audit) {
  return audit.filter((record) => record.record_type === 'mode_envelope');
}

async function legalAudit(worker) {
  return worker.evaluate(() => globalThis.__OFCA_LEGAL_ACTIVATION_AUDIT__());
}

async function captureStatus(worker) {
  const { consentMode, capturePhase } = await extensionState(worker);
  return { consentMode, capturePhase };
}

async function writeRuntimeProof(proof) {
  const filename = process.env.OFCA_LEGAL_RUNTIME_PROOF_PATH;
  if (!filename) return;
  const resolved = path.resolve(filename);
  await mkdir(path.dirname(resolved), { recursive: true });
  await writeFile(resolved, `${JSON.stringify(proof, null, 2)}\n`, 'utf8');
}

test('runtime Legal flow proves Preview activation then distinct Full upgrade evidence', async () => {
  test.slow();
  assertBuiltExtension();
  const temporaryRoot = await mkdtemp(path.join(tmpdir(), 'ofca-legal-activation-e2e-'));
  const browserProfile = path.join(temporaryRoot, 'chromium-profile');
  let context = null;
  const pageErrors = [];
  const proofSteps = [];

  try {
    context = await launchExtensionBrowser(browserProfile);
    const worker = await extensionWorker(context);
    const actualExtensionId = extensionId(worker);
    const setup = await openSetup(context, actualExtensionId, pageErrors);

    await test.step('Terms → risk → automatic validation → Enable Preview', async () => {
      await configureSyntheticLegalBindings(worker, setup);
      await completePreModeLegalActions(setup, 'preview', proofSteps);
      await enablePreviewAnalytics(context, setup, worker);
      await expect(setup.locator('#journey-title')).toHaveText('Preview');
      await expect.poll(() => captureStatus(worker)).toEqual({ consentMode: 'preview', capturePhase: 'preview' });
      proofSteps.push('Enable Preview');
    });

    const auditAfterPreview = await legalAudit(worker);
    const previewModes = modeRecords(auditAfterPreview);
    expect(auditAfterPreview).toHaveLength(3);
    expect(auditAfterPreview[0].legal_meaning).toBe('terms');
    expect(auditAfterPreview[1].legal_meaning).toBe('risk_disclosure');
    expect(previewModes).toHaveLength(1);
    const [terms, risk] = auditAfterPreview;
    expect(terms.transaction_id).toBe(risk.transaction_id);
    expect(previewModes[0]).toMatchObject({
      transaction_id: terms.transaction_id, terms_event_id: terms.event_id, risk_event_id: risk.event_id,
    });
    expect(previewModes[0].envelope.actions.terms.timestamp).toBe(terms.occurred_at);
    expect(previewModes[0].envelope.actions.risk_disclosure.timestamp).toBe(risk.occurred_at);
    expect(previewModes[0].envelope.selected_mode).toBe('preview');
    expect(previewModes[0].envelope.event_type).toBe('initial_activation');
    expect(previewModes[0].envelope.actions.extension_data_handling.action).toBe('preview_only');

    const previewRecordBeforeUpgrade = structuredClone(previewModes[0]);

    await test.step('Preview → synthetic browser task → visible Full disclosure → Enable Full analytics', async () => {
      await upgradePreviewToFull(context, setup, worker, proofSteps);
      await expect(setup.locator('#desktop-entry')).toBeVisible();
      await expect.poll(() => captureStatus(worker)).toEqual({ consentMode: 'full', capturePhase: 'identity' });
      proofSteps.push('Enable Full analytics');
    });

    const auditAfterUpgrade = await legalAudit(worker);
    const upgradedModes = modeRecords(auditAfterUpgrade);
    expect(auditAfterUpgrade).toHaveLength(4);
    expect(auditAfterUpgrade.slice(0, 3)).toEqual(auditAfterPreview);
    expect(upgradedModes).toHaveLength(2);
    expect(upgradedModes[0]).toEqual(previewRecordBeforeUpgrade);

    const full = upgradedModes[1];
    expect(full.event_id).not.toBe(previewRecordBeforeUpgrade.event_id);
    expect(full.transaction_id).not.toBe(previewRecordBeforeUpgrade.transaction_id);
    expect(full.terms_event_id).toBe(terms.event_id);
    expect(full.risk_event_id).toBe(risk.event_id);
    expect(full.envelope.selected_mode).toBe('full');
    expect(full.envelope.event_type).toBe('mode_upgrade');
    expect(full.envelope.actions.extension_data_handling.action).toBe('affirmatively_authorized');
    expect(full.envelope.actions.terms.action).toBe('previously_accepted');
    expect(full.envelope.actions.risk_disclosure.action).toBe('previously_acknowledged');
    expect(full.envelope.actions.terms.timestamp)
      .toBe(previewRecordBeforeUpgrade.envelope.actions.terms.timestamp);
    expect(full.envelope.actions.risk_disclosure.timestamp)
      .toBe(previewRecordBeforeUpgrade.envelope.actions.risk_disclosure.timestamp);
    expect(Date.parse(full.envelope.occurred_at))
      .toBeGreaterThanOrEqual(Date.parse(previewRecordBeforeUpgrade.envelope.occurred_at));

    expect(pageErrors).toEqual([]);
    assertActivationRuntimeFlow(proofSteps);
    await writeRuntimeProof({
      schema: 'ofca-legal-activation-runtime-proof/v1',
      product_revision: process.env.OFCA_PRODUCT_REVISION ?? null,
      synthetic_instrument_bindings: true,
      extension_id: actualExtensionId,
      user_flow: proofSteps,
      disclosure_assertions: [
        'message content',
        'same-computer transfer',
        'seven-day pending expiry, 90-day default, existing 30-day message limits and 90-day analysis limit',
        'companion deletion boundary',
        'other people information',
        'Extension Privacy Notice link',
      ],
      audit_after_preview: auditAfterPreview,
      audit_after_full_upgrade: auditAfterUpgrade,
      preview_record_preserved: true,
      distinct_mode_upgrade_event: true,
      page_errors: pageErrors,
    });
  } finally {
    await context?.close();
    await rm(temporaryRoot, { recursive: true, force: true });
  }
});
