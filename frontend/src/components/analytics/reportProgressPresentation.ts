import type { RecurringReportProgressProps, ReportProgressStep } from './RecurringReportProgress';
import type { useRecurringReport } from '../../hooks/useRecurringReport';
import type { ReportModelProgress } from '../../services/nlpDependenciesApi';

type Frame = Pick<RecurringReportProgressProps, 'liveStatus' | 'steps' | 'meter' | 'footer'>;
const number = new Intl.NumberFormat();
const n = (value: number) => number.format(value);
const step = (status: ReportProgressStep['status'], label: string, detail?: string): ReportProgressStep => ({ status, label, detail });
const messages = (value: number) => `${n(value)} ${value === 1 ? 'message' : 'messages'}`;

export function reportProgressPresentation(files: ReportModelProgress, observation: ReturnType<typeof useRecurringReport>): Frame {
  const { current, complete, kind, minutes, lostEstimate } = observation;
  const steps: Frame['steps'] = {
    unlock: step('done', 'Full report unlocked', 'On this computer'),
    files: step('next', 'Getting the analysis files'),
    scan: step('next', 'Finding your fan messages'),
    read: step('next', 'Reading each message'),
    finish: step('next', 'Finishing your report'),
  };
  const footer = { title: 'This updates by itself', detail: '', estimated: false };
  let meter: Frame['meter'] = { label: 'Reading starts after the analysis files are ready' };
  if (files.phase !== 'ready') {
    const op = files.operation;
    const bytes = op?.saved_bytes == null ? '' : op.total_bytes == null
      ? `${n(op.saved_bytes)} bytes saved` : `${n(op.saved_bytes)} of ${n(op.total_bytes)} bytes saved`;
    const states: Record<Exclude<ReportModelProgress['phase'], 'ready'>, ReportProgressStep> = {
      checking: step('current', 'Checking the analysis files'),
      acquiring: step('current', 'Downloading the analysis files', 'Needed before reading starts'),
      interrupted: step('waiting', "Can't download the analysis files", op?.retry_scheduled ? 'The app keeps trying by itself'
        : op?.transfer_issue === 'disk_space' ? 'Free some space, then select Resume download.' : 'Select Resume download to try again.'),
      paused: step('waiting', 'Download paused', 'Select Resume download to continue.'),
      missing: step('waiting', 'Get the analysis files', 'Review the download below.'),
      installed: step('waiting', 'Prepare the analysis files', 'Select Prepare for this session.'),
      unavailable: step('waiting', 'Analysis files unavailable', 'Check the file status below.'),
    };
    steps.files = states[files.phase];
    if (bytes) meter = { label: bytes };
    return { steps, meter, footer, liveStatus: steps.files.label };
  }
  steps.files = step('done', 'Analysis files ready');
  if (!current) {
    const label = kind === 'denied' ? 'Check your access to this report' : kind === 'error'
      ? 'Couldn’t check progress' : 'Waiting for processing status';
    steps.scan = step('waiting', label);
    return { steps, meter: { label }, footer, liveStatus: label };
  }
  const read = current.assessed + current.partly_read;
  const partial = current.partly_read ? `${n(current.partly_read)} partly read` : '';
  const skipped = current.unreadable ? `${n(current.unreadable)} couldn't be read` : '';
  const details = [partial, skipped].filter(Boolean).join(' · ');
  if (!current.scan_complete) {
    steps.scan = step(current.mode === 'paused' ? 'waiting' : 'current', current.mode === 'paused'
      ? 'Processing is paused' : 'Finding your fan messages', `${n(current.discovered)} found so far`);
    if (current.running || read || current.unreadable) {
      steps.read = step(current.running ? 'current' : 'waiting', 'Reading each message',
        [`${n(current.assessed)} read so far`, details].filter(Boolean).join(' · '));
    }
    return { steps, meter: { value: n(read), label: 'messages read so far', hint: 'The total shows once every message is found' },
      footer, liveStatus: steps.scan.label };
  }
  steps.scan = step('done', `Found ${n(current.discovered)} fan ${current.discovered === 1 ? 'message' : 'messages'}`);
  const processed = read + current.unreadable;
  const terminal = current.pending === 0 && current.running === 0;
  const count = `${n(processed)} of ${n(current.discovered)} messages`;
  // Keep the last reading percentage below 100 until every item is terminal.
  const percent = processed === current.discovered ? 100 : Math.min(99, Math.floor(100 * processed / current.discovered));
  meter = current.discovered ? { label: count, value: `${percent}%`,
    progress: { now: processed, total: current.discovered, label: 'Messages processed', valueText: count } }
    : { label: 'No eligible fan messages found' };
  const outcomes = [`${n(current.assessed)} read`, details].filter(Boolean).join(' · ');
  steps.read = terminal ? step('done', `Read ${messages(read)}`,
    [partial, skipped && `${skipped} and don't count`].filter(Boolean).join(' · '))
    : step(current.running ? 'current' : 'waiting', current.mode === 'paused' ? 'Processing is paused'
      : current.running ? 'Reading each message' : 'Waiting to read the next message', outcomes);
  if (terminal) {
    steps.finish = complete ? step('done', 'Full report ready')
      : current.notification_revision > current.acknowledged_revision ? step('current', 'Finishing your report', 'Checking quotes against your messages')
      : step('waiting', 'Waiting for the saved report');
    if (steps.finish.status === 'current') footer.title = 'Your report opens here by itself';
  } else if (minutes !== null) {
    footer.title = `About ${n(minutes)} ${minutes === 1 ? 'minute' : 'minutes'} left`;
    footer.detail = 'Based on the last 15 minutes of reading';
    footer.estimated = true;
  } else if (current.mode === 'enabled' && current.discovered - processed >= 500) {
    footer.detail = lostEstimate ? 'Time left shows again once the app has measured its speed.'
      : 'Time left shows once the app has measured its speed.';
  }
  return { steps, meter, footer, liveStatus: terminal ? steps.finish.label : steps.read.label };
}
