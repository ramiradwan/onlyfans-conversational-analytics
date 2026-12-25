export const quitAndOpen = 'Quit the app from its tray icon, then open it to try again.';
// Reopening the app is no help while it tries again by itself. This stands in place of that advice then.
export const keepsTrying = 'The app keeps trying.';

const analytics = 'We couldn’t open your analytics.';
const report = 'We couldn’t open your report.';

export const startupCopy = {
  inbox: { starting: 'Opening your inbox…', unavailable: 'We couldn’t open your inbox. ' + quitAndOpen },
  analytics: { starting: 'Getting your analytics ready…', unavailable: `${analytics} ${quitAndOpen}`, retrying: `${analytics} ${keepsTrying}` },
  report: { starting: 'Getting your report ready…', unavailable: `${report} ${quitAndOpen}`, retrying: `${report} ${keepsTrying}` },
};
export const isFailure = (line: string) => line.endsWith(quitAndOpen)
  || line === startupCopy.analytics.retrying || line === startupCopy.report.retrying;

// The words for the startup work that the service names. A step without words keeps the line above.
const steps: Record<string, string> = {
  messages_check: 'Checking your messages…',
  inbox_check: 'Checking your inbox…',
  analytics_check: 'Checking your analytics…',
  inbox_update: 'Updating your inbox…',
};
export const stepCopy = (step: string | undefined) => step !== undefined && Object.hasOwn(steps, step) ? steps[step] : null;
