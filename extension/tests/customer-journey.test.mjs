import assert from 'node:assert/strict';
import test from 'node:test';

import {
  CUSTOMER_STATES,
  accountSetup,
  deriveCustomerJourney,
  desktopSetup,
  missingAccount,
} from '../runtime/customer-journey.mts';

function status({ mode = 'full', phase = 'identity', transport = 'disconnected', sleeping = false, account = 'known' } = {}) {
  return {
    consent: { mode },
    phase,
    delivery: { transport_state: transport, browser_tab_sleeping: sleeping },
    observer: { account },
  };
}

const pairing = (state) => ({ state, comparison_code: null });
const readiness = (commercial_authority, analysis_admission = 'blocked') => ({
  commercial_authority,
  analysis_admission,
});

test('Preview remains independent of the desktop app', () => {
  const result = deriveCustomerJourney({
    status: status({ mode: 'preview', phase: 'preview' }),
    pairing: pairing('unpaired'),
    desktopRuntimeReachable: false,
  });
  assert.equal(result.id, CUSTOMER_STATES.PREVIEW_AVAILABLE);
  assert.equal(result.primaryAction, 'review_full');
  assert.equal(result.primaryLabel, 'Set up Full analytics for Windows');
});

test('analytics off reopens the mode choice only when it is available', () => {
  const available = deriveCustomerJourney({
    status: status({ mode: 'off', phase: 'off' }),
    pairing: pairing('unpaired'),
    modeChoiceAvailable: true,
  });
  assert.equal(available.id, CUSTOMER_STATES.ANALYTICS_OFF);
  assert.equal(available.primaryAction, 'choose_mode');
  assert.equal(available.primaryLabel, 'Set up Preview');

  const unavailable = deriveCustomerJourney({
    status: status({ mode: 'off', phase: 'off' }),
    pairing: pairing('unpaired'),
  });
  assert.equal(unavailable.id, CUSTOMER_STATES.ANALYTICS_OFF);
  assert.equal(unavailable.primaryAction, null);
});

test('paused analytics offer resume only when no review is pending', () => {
  const resumable = deriveCustomerJourney({
    status: status({ mode: 'paused', phase: 'paused' }),
    pairing: pairing('paired'),
    desktopRuntimeReachable: true,
    resumeAvailable: true,
  });
  assert.equal(resumable.id, CUSTOMER_STATES.PAUSED);
  assert.equal(resumable.primaryAction, 'resume');
  assert.doesNotMatch(resumable.title, /Preview/);

  const reviewFirst = deriveCustomerJourney({
    status: status({ mode: 'paused', phase: 'paused' }),
    pairing: pairing('paired'),
    desktopRuntimeReachable: true,
  });
  assert.equal(reviewFirst.id, CUSTOMER_STATES.PAUSED);
  assert.equal(reviewFirst.primaryAction, null);
  assert.match(reviewFirst.body, /Review the updated information/);

  const reviewReady = deriveCustomerJourney({
    status: status({ mode: 'paused', phase: 'paused' }),
    pairing: pairing('paired'),
    desktopRuntimeReachable: true,
    modeChoiceAvailable: true,
  });
  assert.equal(reviewReady.primaryAction, 'choose_mode');
});

test('first Full attempt explains that the desktop app is required', () => {
  const result = deriveCustomerJourney({
    status: status(),
    pairing: pairing('unpaired'),
    desktopRuntimeReachable: false,
    desktopDownloadAvailable: true,
  });
  assert.equal(result.id, CUSTOMER_STATES.DESKTOP_APP_NEEDED);
  assert.equal(result.primaryAction, 'open_desktop');
  assert.equal(result.secondaryAction, 'install_desktop');
  assert.match(result.body, /Open the desktop app/);
  assert.doesNotMatch(result.body, /Preview/);

  const noDownload = deriveCustomerJourney({
    status: status(),
    pairing: pairing('unpaired'),
    desktopRuntimeReachable: false,
  });
  assert.equal(noDownload.primaryAction, 'open_desktop');
  assert.doesNotMatch(noDownload.body, /Preview/);
});

test('an older desktop app offers the download first and opening the app second', () => {
  // Without a session the extension can't confirm that the desktop is reachable, so both readings count.
  for (const desktopRuntimeReachable of [false, true]) {
    const input = { status: status(), pairing: pairing('desktop_update_needed'), desktopRuntimeReachable };
    const wording = { id: CUSTOMER_STATES.DESKTOP_UPDATE_NEEDED, tone: 'warning',
      title: 'Update the desktop app', body: 'Install the update, then choose “Connect extension” in the app.' };
    assert.deepEqual(deriveCustomerJourney({ ...input, desktopDownloadAvailable: true }), { ...wording,
      primaryAction: 'install_desktop', primaryLabel: 'Download update',
      secondaryAction: 'open_desktop', secondaryLabel: 'Open desktop app' });
    assert.deepEqual(deriveCustomerJourney(input), { ...wording,
      primaryAction: 'open_desktop', primaryLabel: 'Open desktop app', secondaryAction: null, secondaryLabel: null });
  }
});

test('returning paired user gets an unconfirmed connection without assuming the app stopped', () => {
  for (const ready of [status(), status({ phase: 'full', account: 'missing' })]) {
    const result = deriveCustomerJourney({ status: ready, pairing: pairing('paired'), desktopRuntimeReachable: false });
    assert.equal(result.id, CUSTOMER_STATES.DESKTOP_APP_UNAVAILABLE);
    assert.equal(result.title, 'Connection not confirmed');
    assert.doesNotMatch(result.title + result.body, /app.*(closed|stopped|unavailable)/i);
    assert.equal(result.body, 'Open the desktop app to finish connecting.');
    assert.equal(result.primaryAction, 'open_desktop');
    assert.equal(result.primaryLabel, 'Open desktop app');
  }
});

test('a confirmed active connection attempt differs from an unconfirmed result', () => {
  const input = { status: status({ transport: 'authenticating' }), pairing: pairing('paired'), desktopRuntimeReachable: false };
  const pending = deriveCustomerJourney(input);
  assert.equal(pending.title, 'Connecting to the desktop app');
  assert.equal(pending.tone, 'progress');
  assert.equal(pending.primaryAction, null);
  const unknown = deriveCustomerJourney({ ...input, status: status({ account: 'known' }), connectionRecovery: 'exhausted' });
  assert.equal(unknown.title, 'Connection not confirmed');
  assert.equal(unknown.tone, 'warning');
  assert.notEqual(unknown.title, 'Connecting to the desktop app');
});

test('a missing pairing status never instructs the customer to sign in to OnlyFans', () => {
  const model = { status: status(), pairing: pairing('unavailable'), desktopRuntimeReachable: false };
  const recovering = deriveCustomerJourney({ ...model, connectionRecovery: 'retrying' });
  assert.equal(recovering.title, 'Reconnecting to the extension');
  assert.equal(recovering.primaryAction, null);
  const exhausted = deriveCustomerJourney({ ...model, connectionRecovery: 'exhausted' });
  assert.equal(exhausted.title, 'Can’t check the connection right now.');
  assert.equal(exhausted.primaryAction, null);
  assert.equal(exhausted.primaryLabel, null);
  assert.doesNotMatch(exhausted.title + exhausted.body, /sign in|enable extension|desktop app closed|try again/i);
});

test('missing site permission cannot inherit the old Full-ready state', () => {
  for (const mode of ['preview', 'full']) {
    const output = deriveCustomerJourney({
      status: status({ mode, phase: 'permission_required', transport: 'authenticated' }),
      pairing: pairing('paired'), desktopRuntimeReachable: true,
      analysisReadiness: readiness('active', 'admitted'),
    });
    assert.notEqual(output.id, CUSTOMER_STATES.FULL_READY);
    assert.equal(output.title, 'Allow access to onlyfans.com');
    assert.equal(output.primaryAction, 'restore_access');
  }
});

test('revoked analytics require a new mode choice, not permission reactivation', () => {
  const model = { status: status({ mode: 'revoked', phase: 'revoked', transport: 'authenticated' }),
    pairing: pairing('paired'), desktopRuntimeReachable: true, analysisReadiness: readiness('active', 'admitted') };
  const off = deriveCustomerJourney(model);
  assert.equal(off.id, CUSTOMER_STATES.ANALYTICS_OFF);
  assert.equal(off.title, 'Analytics is off');
  for (const granted of [true, false]) {
    const revoked = deriveCustomerJourney({ ...model,
      status: { ...model.status, onlyfans_permission: granted, history_permission: true } });
    assert.equal(revoked.title, 'Analytics is off');
    assert.equal(revoked.body, '');
    assert.equal(revoked.primaryAction, null);
  }
  assert.equal(off.primaryAction, null);
  assert.doesNotMatch(off.title + off.body, /allow site access|ready/i);
  assert.equal(deriveCustomerJourney({ ...model, modeChoiceAvailable: true }).primaryAction, 'choose_mode');
});

test('running desktop app with no usable creator context explains setup is incomplete', () => {
  const result = deriveCustomerJourney({
    status: status({ account: 'missing' }),
    pairing: pairing('setup_incomplete'),
    desktopRuntimeReachable: true,
  });
  assert.equal(result.id, CUSTOMER_STATES.SETUP_INCOMPLETE);
  assert.equal(result.title, 'The app doesn’t see your OnlyFans account');
  assert.equal(result.primaryLabel, 'Open the OnlyFans tab');
  assert.equal(result.secondaryAction, null);
});

test('every state without an account has its own words, on the page and in settings', () => {
  const words = {
    waiting: ['Opening OnlyFans…', '', null],
    silent: ['The extension can’t read the OnlyFans tab', '', 'Open the OnlyFans tab'],
    unread: ['The extension can’t read your open OnlyFans tab', '', 'Open a new OnlyFans tab'],
    missing: ['The app doesn’t see your OnlyFans account', 'Check that you’re signed in to OnlyFans.', 'Open the OnlyFans tab'],
  };
  const titles = Object.values(accountSetup).map(({ title }) => title);
  assert.deepEqual(Object.keys(accountSetup).sort(), Object.keys(words).sort());
  for (const account of ['known', ...Object.keys(words)]) {
    assert.equal(missingAccount(status({ account })), accountSetup[account] ?? null);
    assert.equal(missingAccount(status({ account, phase: 'full' })), null);
    for (const state of ['unpaired', 'setup_incomplete', 'desktop_not_ready', 'paired']) for (const desktopRuntimeReachable of [false, true]) {
      const shown = deriveCustomerJourney({ status: status({ account }), pairing: pairing(state), desktopRuntimeReachable }, { setup: true });
      if (account === 'known') { assert.ok(!titles.includes(shown.title), state); continue; }
      assert.deepEqual([shown.title, shown.body, shown.primaryLabel], words[account], state);
      assert.equal(shown.primaryAction, words[account][2] && 'open_creator_account');
      assert.equal(shown.tone, words[account][2] ? 'warning' : 'progress');
      assert.equal(shown.secondaryAction, null);
    }
    // These describe a step that is under way, or an extension that doesn't answer.
    for (const state of ['pairing', 'compare', 'pairing_failed', 'unavailable']) {
      const shown = deriveCustomerJourney({ status: status({ account }), pairing: pairing(state), desktopRuntimeReachable: false }, { setup: true });
      assert.ok(!titles.includes(shown.title), state);
    }
  }
});

test('running desktop app advances an unpaired user to pairing', () => {
  const result = deriveCustomerJourney({
    status: status(),
    pairing: pairing('unpaired'),
    desktopRuntimeReachable: true,
  });
  assert.equal(result.id, CUSTOMER_STATES.PAIRING_REQUIRED);
  assert.equal(result.primaryLabel, 'Connect extension');
});

test('pairing progress explains comparison and never claims success early', () => {
  const connecting = deriveCustomerJourney({
    status: status(), pairing: pairing('pairing'), desktopRuntimeReachable: true,
  });
  assert.equal(connecting.id, CUSTOMER_STATES.PAIRING_IN_PROGRESS);
  assert.match(connecting.body, /Keep this page open/);

  const compare = deriveCustomerJourney({
    status: status(), pairing: pairing('compare'), desktopRuntimeReachable: true,
  });
  assert.equal(compare.id, CUSTOMER_STATES.PAIRING_IN_PROGRESS);
  assert.match(compare.body, /same code/);
  assert.match(compare.body, /confirm there/);
});

test('pairing failure gives the explicit Connect instruction', () => {
  const result = deriveCustomerJourney({
    status: status(), pairing: pairing('pairing_failed'), desktopRuntimeReachable: true,
  });
  assert.equal(result.id, CUSTOMER_STATES.PAIRING_FAILED);
  assert.equal(result.body, 'In the desktop app, choose Connect extension.');
  assert.equal(result.primaryAction, 'pair');
  assert.equal(result.primaryLabel, 'Try connection again');
});

test('pairing before the desktop app is ready names the desktop step first', () => {
  const result = deriveCustomerJourney({
    status: status(), pairing: pairing('desktop_not_ready'), desktopRuntimeReachable: true,
  });
  assert.equal(result.id, CUSTOMER_STATES.PAIRING_NOT_READY);
  assert.equal(result.tone, 'warning');
  assert.equal(result.primaryAction, 'open_desktop_settings');
  assert.equal(result.secondaryAction, 'pair');
  assert.match(result.body, /Connect extension/);
  assert.doesNotMatch(`${result.title} ${result.body}`, /fail|error|window/i);

  const stopped = deriveCustomerJourney({
    status: status(), pairing: pairing('desktop_not_ready'), desktopRuntimeReachable: false,
  });
  assert.equal(stopped.id, CUSTOMER_STATES.DESKTOP_APP_NEEDED);
});

test('authenticated local transport alone enters activation checking, never Full-ready', () => {
  const result = deriveCustomerJourney({
    status: status({ phase: 'full', transport: 'authenticated' }),
    pairing: pairing('paired'),
    desktopRuntimeReachable: true,
  });
  assert.notEqual(result.id, CUSTOMER_STATES.FULL_READY);
  assert.equal(result.id, CUSTOMER_STATES.ACTIVATION_CHECKING);
  assert.equal(result.title, 'Checking activation');
});

test('optional Full analytics setup keeps desktop access available without protocol fields', () => {
  const result = deriveCustomerJourney({
    status: status({ phase: 'full', transport: 'authenticated' }),
    pairing: pairing('paired'),
    desktopRuntimeReachable: true,
    analysisReadiness: readiness('required'),
  });
  assert.equal(result.id, CUSTOMER_STATES.ACTIVATION_REQUIRED);
  assert.equal(result.title, 'Set up Full analytics');
  assert.equal(result.primaryAction, 'open_dashboard');
  assert.equal(result.primaryLabel, 'Open desktop app');
  assert.equal(result.secondaryAction, null);
  assert.equal(result.secondaryLabel, null);
  assert.match(result.body, /Settings in the desktop app/);
  assert.doesNotMatch(
    `${result.title} ${result.body} ${result.primaryLabel} ${result.secondaryLabel}`,
    /CapabilityLicense|package|seat[_ ]?id|license[_ ]?id|issuance[_ ]?id|JWS|proof challenge|installation key JKT|commercial exchange/i,
  );
});

test('commercial status never removes desktop access after the browser is connected', () => {
  for (const authority of ['unknown', 'required', 'unavailable', 'active']) {
    const result = deriveCustomerJourney({
      status: status({ phase: 'full', transport: 'authenticated' }),
      pairing: pairing('paired'),
      desktopRuntimeReachable: true,
      analysisReadiness: readiness(authority),
    });
    assert.ok([result.primaryAction, result.secondaryAction].includes('open_dashboard'), authority);
    assert.notEqual(result.id, CUSTOMER_STATES.FULL_READY, 'desktop access does not imply licensed analysis');
  }
});

test('unavailable analysis offers only the desktop action without promising an update', () => {
  const input = {
    status: status({ phase: 'full', transport: 'authenticated' }),
    pairing: pairing('paired'),
    desktopRuntimeReachable: true,
  };
  for (const [analysisReadiness, id, title, setupTitle] of [
    [readiness('unavailable'), CUSTOMER_STATES.ACTIVATION_UNAVAILABLE, "Couldn't check activation", 'Can’t check Full analytics right now'],
    [{ commercial_authority: 'active' }, CUSTOMER_STATES.FULL_UNAVAILABLE, 'Analysis status unavailable', 'Can’t check analysis right now'],
  ]) {
    for (const setup of [false, true]) {
      assert.deepEqual(deriveCustomerJourney({ ...input, analysisReadiness }, { setup }), {
        id, title: setup ? setupTitle : title,
        tone: id === CUSTOMER_STATES.ACTIVATION_UNAVAILABLE ? 'error' : 'warning',
        body: '', primaryAction: 'open_dashboard', primaryLabel: 'Open desktop app',
        secondaryAction: null, secondaryLabel: null,
      });
    }
  }
});

test('commercial authority alone renders activation active but not Full-ready', () => {
  const result = deriveCustomerJourney({
    status: status({ phase: 'full', transport: 'authenticated' }),
    pairing: pairing('paired'),
    desktopRuntimeReachable: true,
    analysisReadiness: readiness('active', 'blocked'),
  });
  assert.equal(result.id, CUSTOMER_STATES.ACTIVATION_ACTIVE);
  assert.equal(result.title, "New messages aren't being analyzed");
  assert.notEqual(result.id, CUSTOMER_STATES.FULL_READY);
  assert.equal(result.body, '');
  assert.equal(result.primaryAction, 'open_dashboard');
  assert.equal(result.primaryLabel, 'Open desktop app');
  assert.equal(result.secondaryAction, null);
});

test('sleeping OnlyFans tab has a direct recovery action after activation', () => {
  const result = deriveCustomerJourney({
    status: status({ phase: 'full', transport: 'authenticated', sleeping: true }),
    pairing: pairing('paired'),
    desktopRuntimeReachable: true,
    analysisReadiness: readiness('active', 'blocked'),
  });
  assert.equal(result.id, CUSTOMER_STATES.FULL_UNAVAILABLE);
  assert.equal(result.title, 'Open the creator site to continue');
  assert.equal(result.primaryAction, 'open_creator_account');
  assert.equal(result.primaryLabel, 'Open the OnlyFans tab');
  assert.equal(result.body, 'Your browser paused the OnlyFans tab. Open it to continue.');
  assert.doesNotMatch(result.body, /resume automatically|ready/i);
});

test('Full is ready only after secure delivery, commercial authority, and analysis admission', () => {
  const notReady = deriveCustomerJourney({
    status: status({ phase: 'full', transport: 'authenticating' }),
    pairing: pairing('paired'),
    desktopRuntimeReachable: true,
    analysisReadiness: readiness('active', 'admitted'),
  });
  assert.equal(notReady.id, CUSTOMER_STATES.FULL_UNAVAILABLE);

  const ready = deriveCustomerJourney({
    status: status({ phase: 'full', transport: 'authenticated' }),
    pairing: pairing('paired'),
    desktopRuntimeReachable: true,
    analysisReadiness: readiness('active', 'admitted'),
  });
  assert.equal(ready.id, CUSTOMER_STATES.FULL_READY);
  assert.equal(ready.primaryLabel, 'Open analysis');
  assert.equal(ready.title, 'Your analysis is ready');
});


test('D1 setup shows Full analytics is on with admission alone', () => {
  const input = {
    status: status({ phase: 'full', transport: 'authenticated' }),
    pairing: pairing('paired'),
    desktopRuntimeReachable: true,
    analysisReadiness: readiness('active', 'admitted'),
  };
  const setup = { setup: true };
  const result = deriveCustomerJourney(input, setup);
  assert.equal(result.title, 'Full analytics is on');
  assert.equal(result.body, 'Insights appear in the desktop app.');
  assert.equal(result.primaryLabel, 'Open desktop app');
  assert.equal(result.primaryAction, 'open_dashboard');
  for (const evidence of [readiness('required'), readiness('active'), readiness('unavailable')]) {
    assert.notEqual(deriveCustomerJourney({ ...input, analysisReadiness: evidence }, setup).id, CUSTOMER_STATES.FULL_READY);
  }
  const sleeping = deriveCustomerJourney({ ...input,
    status: status({ phase: 'full', transport: 'authenticated', sleeping: true }) }, setup);
  assert.equal(sleeping.title, 'Updates paused');
  assert.equal(sleeping.body, 'Your browser paused the OnlyFans tab. Open it to continue.');
  assert.equal(sleeping.primaryLabel, 'Open the OnlyFans tab');
  assert.equal(sleeping.primaryAction, 'open_creator_account');
});

test('setup unavailable readiness reports a terminal state and keeps the desktop action', () => {
  const result = deriveCustomerJourney({
    status: status({ phase: 'full', transport: 'authenticated' }),
    pairing: pairing('paired'),
    desktopRuntimeReachable: true,
    analysisReadiness: readiness('unavailable'),
  }, { setup: true });
  assert.equal(result.title, 'Can’t check Full analytics right now');
  assert.equal(result.body, '');
  assert.equal(result.primaryAction, 'open_dashboard');
  assert.equal(result.primaryLabel, 'Open desktop app');
  assert.equal(result.secondaryAction, null);
});
