// Names a longer step of the start in the status line. The host passes on the phase that the
// service reported and whether this start has included an update. Both are shown and grant nothing.
(() => {
  const AFTER_MS = 2000;
  const HOLD_MS = 1000;
  const lines = {
    checking: 'Checking your saved data…',
    checkpointing: 'Saving a copy before the update…',
    migrating: 'Updating your saved data…',
    finishing: 'Finishing the update…',
  };
  const line = document.querySelector('.status-line [role="status"]');
  const general = line.textContent;
  let running = null;
  let shown = null;
  let timer;

  // A step is named after 2 seconds of it, so a short one never shows. A line stays for 1 second
  // from when it was first said, so it can be read.
  function settle() {
    clearTimeout(timer);
    const now = performance.now();
    let next = null;
    if (running && shown?.step === running.step) next = shown;
    else if (running && now - running.since >= AFTER_MS) next = { step: running.step, since: now };
    else if (shown && now - shown.since < HOLD_MS) next = shown;
    shown = next;
    const text = shown ? lines[shown.step] : general;
    if (line.textContent !== text) line.textContent = text;
    const due = shown && shown.step !== running?.step ? shown.since + HOLD_MS : !shown && running ? running.since + AFTER_MS : null;
    if (due !== null) timer = setTimeout(settle, Math.max(0, due - now));
  }

  window.addEventListener('desktop-start-phase', event => {
    const { phase, updated } = event.detail ?? {};
    const step = phase === 'validating' ? (updated === true ? 'finishing' : null)
      : ['checking', 'checkpointing', 'migrating'].includes(phase) ? phase : null;
    if (step !== (running?.step ?? null)) running = step ? { step, since: performance.now() } : null;
    settle();
  });
})();
