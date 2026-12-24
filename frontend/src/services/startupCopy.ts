export const quitAndOpen = 'Quit the app from its tray icon, then open it to try again.';

export const startupCopy = {
  inbox: { starting: 'Opening your inbox…', unavailable: 'We couldn’t open your inbox. ' + quitAndOpen },
  analytics: { starting: 'Getting your analytics ready…', unavailable: 'We couldn’t open your analytics. ' + quitAndOpen },
  report: { starting: 'Getting your report ready…', unavailable: 'We couldn’t open your report. ' + quitAndOpen },
};

// The words for the startup work that the service names. A step without words keeps the line above.
const steps: Record<string, string> = {
  messages_check: 'Checking your messages…',
  inbox_check: 'Checking your inbox…',
  analytics_check: 'Checking your analytics…',
  inbox_update: 'Updating your inbox…',
};
export const stepCopy = (step: string | undefined) => step !== undefined && Object.hasOwn(steps, step) ? steps[step] : null;
