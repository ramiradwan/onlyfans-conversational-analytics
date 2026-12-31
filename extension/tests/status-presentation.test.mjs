import assert from 'node:assert/strict';
import test from 'node:test';
import * as presentation from '../ui/presentation.mts';
import { openCreatorAccount } from '../runtime/creator-navigation.mts';

const model = () => ({ status: { consent: { mode: 'full' }, phase: 'full', reload_required: false,
  delivery: { transport_state: 'authenticated' } }, pairing: { state: 'paired' }, desktopRuntimeReachable: true,
  legal: { configured: true, requires_reauthorization: false }, analysisReadiness: { commercial_authority: 'active', analysis_admission: 'admitted' } });

test('popup readiness uses one precedence and never says Ready while disconnected', () => {
  assert.equal(typeof presentation.statusLabel, 'function');
  assert.equal(presentation.statusLabel(model()), 'Ready');
  for (const transport_state of ['disconnected', 'connecting', 'unauthenticated']) {
    const value = model(); value.status.delivery.transport_state = transport_state;
    assert.notEqual(presentation.statusLabel(value), 'Ready');
  }
  const value = model();
  value.desktopRuntimeReachable = false;
  assert.equal(presentation.statusLabel(value), 'Connection not confirmed');
  value.status.consent.mode = 'paused';
  assert.equal(presentation.statusLabel(value), 'Paused');
  value.status.phase = 'permission_required';
  assert.equal(presentation.statusLabel(value), 'Needs access');
  value.status.observer = { helper: 'closed' };
  assert.equal(presentation.statusLabel(value), 'Needs access');
  value.status.phase = 'full';
  assert.equal(presentation.statusLabel(value), 'Paused');
  value.status.consent.mode = 'full';
  assert.equal(presentation.statusLabel(value), 'Background tab closed');
  value.status = null;
  assert.equal(presentation.statusLabel(value), 'Checking…');
});

test('revocation stops analytics independently of the remaining permissions', () => {
  for (const onlyfans_permission of [true, false]) for (const history_permission of [true, false]) {
    const status = { consent: { mode: 'revoked' }, phase: 'revoked', history_permission, onlyfans_permission };
    assert.equal(presentation.phaseLabel(status), 'Analytics is off');
    assert.doesNotMatch(presentation.statusLabel({ status }), /revoked|removed/iu);
  }
});

test('only confirmed pairing and transport establish the desktop connection', () => {
  const m = model();
  assert.equal(presentation.phaseLabel(m.status), 'Full analytics');
  assert.equal(presentation.connectionLabel(m), 'Connected');
  m.status.delivery.transport_state = 'disconnected';
  assert.equal(presentation.connectionLabel(m), 'Connection not confirmed');
  m.pairing.state = 'unavailable';
  assert.equal(presentation.connectionLabel(m), 'Can’t check the connection right now.');
  for (const state of ['unpaired', 'desktop_update_needed']) {
    m.pairing.state = state;
    assert.equal(presentation.connectionLabel(m), 'Not connected');
  }
});

test('paused Full reports the desktop connection independently of activation and analysis', () => {
  const m = model();
  m.status.consent = { mode: 'paused', resume_mode: 'full' };
  m.status.phase = 'paused';
  m.desktopRuntimeReachable = false;
  m.status.delivery.transport_state = 'disconnected';
  for (const [owner, state, connection] of [
    ['desktop', 'paired', 'Connected'],
    ['offline', 'paired', 'Connection not confirmed'],
    ['unknown', 'unavailable', 'Can’t check the connection right now.'],
    ['offline', 'unpaired', 'Not connected'],
  ]) {
    m.status.capture_control_owner = owner;
    m.pairing.state = state;
    assert.deepEqual(presentation.readinessLabels(m), { connection, activation: 'Not checked', analysis: 'Paused' });
  }
  m.status.consent.resume_mode = 'preview';
  assert.equal(presentation.connectionLabel(m), 'Not connected');
  assert.deepEqual(presentation.readinessLabels(m), {
    connection: 'Not needed for Preview', activation: 'Not checked', analysis: 'Not in use',
  });
});

test('desktop control applies to Full, not Preview, and requires a live control channel', () => {
  for (const [mode, resumeMode, channel, expected] of [
    ['preview', null, true, false],
    ['paused', 'preview', true, false],
    ['paused', 'full', true, true],
    ['full', null, true, true],
    ['full', null, false, false],
  ]) {
    const value = model();
    value.status.consent = { mode, resume_mode: resumeMode };
    value.status.capture_control_owner = channel ? 'desktop' : 'offline';
    value.pairing.desktop_control = !channel; // a stale port cannot authorize a transition
    assert.equal(presentation.desktopOwnsCapture(value), expected);
  }
});

test('paired status distinguishes connection, activation and analysis without guessing', () => {
  for (const [transport, authority, admission, expected] of [
    ['authenticating', 'active', 'admitted', 'Connecting…'],
    ['disconnected', 'active', 'admitted', 'Connection not confirmed'],
    ['authenticated', 'required', 'blocked', 'Activation needed'],
    ['authenticated', 'unavailable', 'blocked', 'Needs attention'],
    ['authenticated', 'unknown', 'blocked', 'Checking activation'],
    ['authenticated', 'active', 'blocked', 'Not ready'],
    ['authenticated', 'active', 'unknown', 'Checking analysis'],
  ]) {
    const value = model();
    value.status.delivery.transport_state = transport;
    value.analysisReadiness = { commercial_authority: authority, analysis_admission: admission };
    const presentationState = presentation.statusLabel(value);
    assert.equal(presentationState, expected);
    assert.doesNotMatch(presentationState, /saved data is unchanged/i);
  }
});

test('status and main journey agree on sleeping, pairing and connection recovery', () => {
  const sleeping = model();
  sleeping.status.delivery.browser_tab_sleeping = true;
  assert.equal(presentation.customerJourney({ ...sleeping, config: { desktop_app_download_url: null },
    legal: { ...sleeping.legal, flow: { stage: 'complete' } } }).title, 'Open the creator site to continue');
  assert.equal(presentation.statusLabel(sleeping), 'Browser tab paused');
  assert.notEqual(presentation.readinessLabels(sleeping).analysis, 'Ready');

  const pairing = model();
  pairing.pairing.state = 'compare';
  pairing.desktopRuntimeReachable = false;
  assert.equal(presentation.statusLabel(pairing), 'Confirm connection');
  assert.notEqual(presentation.statusLabel(pairing), 'Ready');

  const reconnecting = model();
  reconnecting.desktopRuntimeReachable = false;
  reconnecting.status.delivery.transport_state = 'connecting';
  assert.equal(presentation.statusLabel(reconnecting), 'Connecting…');
  reconnecting.status.delivery.transport_state = 'disconnected';
  reconnecting.connectionRecovery = 'exhausted';
  assert.equal(presentation.statusLabel(reconnecting), 'Connection not confirmed');

  const extensionLost = model();
  extensionLost.pairing.state = 'unavailable';
  extensionLost.desktopRuntimeReachable = false;
  extensionLost.connectionRecovery = 'retrying';
  assert.equal(presentation.statusLabel(extensionLost), 'Connecting…');
  extensionLost.connectionRecovery = 'exhausted';
  assert.equal(presentation.statusLabel(extensionLost), 'Can’t check the connection right now.');

  const off = model();
  off.status.consent.mode = 'off';
  off.status.observer = { helper: 'closed' };
  assert.notEqual(presentation.statusLabel(off), 'Background tab closed');
});

test('setup derives the current customer journey from confirmed readiness', () => {
  const value = model();
  value.config = { desktop_app_download_url: null };
  value.legal.flow = { stage: 'complete' };
  assert.equal(presentation.customerJourney(value).id, 'full_ready');
});

test('creator navigation only focuses an existing tab or creates a missing one', async () => {
  for (const exists of [true, false]) {
    const calls = [];
    const api = { tabs: {
      async query() { return exists ? [{ id: 7, windowId: 2, active: false }] : []; },
      async update(id, options) { calls.push(['tab', id, options]); },
      async create(options) { calls.push(['create', options]); },
    }, windows: { async update(id, options) { calls.push(['window', id, options]); } } };
    await openCreatorAccount(api);
    if (exists) assert.deepEqual(calls, [['tab', 7, { active: true }], ['window', 2, { focused: true }]]);
    else { assert.equal(calls.length, 1); assert.equal(calls[0][0], 'create'); }
  }
});

test('a failed creator-tab query or focus never creates a replacement tab', async () => {
  for (const failure of ['query', 'focus']) {
    let creates = 0;
    await openCreatorAccount({ tabs: {
      async query() { if (failure === 'query') throw new Error('Query unavailable'); return [{ id: 7 }]; },
      async update() { throw new Error('Focus unavailable'); },
      async create() { creates += 1; },
    } });
    assert.equal(creates, 0);
  }
});
