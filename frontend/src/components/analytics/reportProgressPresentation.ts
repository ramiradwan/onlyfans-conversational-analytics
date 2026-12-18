import type { RecurringReportProgressProps, ReportProgressStep } from './RecurringReportProgress';
import { formatFileSize } from '../../analytics/formatAnalytics';
import type { useRecurringReport } from '../../hooks/useRecurringReport';
import type { ReportModelProgress } from '../../services/nlpDependenciesApi';

type Frame = Pick<RecurringReportProgressProps, 'heading' | 'liveStatus' | 'steps' | 'meter' | 'footer'>;
const number = new Intl.NumberFormat();
const n = (value: number) => number.format(value);
const step = (status: ReportProgressStep['status'], label: string, detail?: string): ReportProgressStep => ({ status, label, detail });
const messages = (value: number) => `${n(value)} ${value === 1 ? 'message' : 'messages'}`;

export function reportProgressPresentation(files: ReportModelProgress, observation: ReturnType<typeof useRecurringReport>, uncertain = false): Frame {
  const { current, complete, kind, minutes, lostEstimate } = observation;
  const steps: Frame['steps'] = {
    unlock: step('done', 'Full report unlocked', 'On this computer'),
    files: step('next', 'Getting the analysis files'),
    scan: step('next', 'Finding your fan messages'),
    read: step('next', 'Reading each message'),
    finish: step('next', 'Finishing your report'),
  };
  const paused = current?.mode === 'paused';
  const heading = paused ? 'Report paused' : files.phase === 'paused' ? 'Download paused' : undefined;
  const footer = { title: paused ? 'See Full report processing below.' : 'This updates by itself', detail: '', estimated: false };
  let meter: Frame['meter'] = { label: paused && ['missing', 'acquiring', 'interrupted', 'paused'].includes(files.phase) ? 'The report needs its download first.'
    : paused ? 'The report needs its files first.' : 'Reading starts after the analysis files are ready' };
  if (files.phase !== 'ready') {
    const op = files.operation;
    if (files.phase !== 'checking' && files.phase !== 'acquiring' && !(files.phase === 'interrupted' && op?.retry_scheduled)) {
      footer.title = '';
    }
    const bytes = op?.saved_bytes == null ? '' : op.total_bytes == null
      ? `${formatFileSize(op.saved_bytes)} saved` : `${formatFileSize(op.saved_bytes)} of ${formatFileSize(op.total_bytes)} saved`;
    const states: Record<Exclude<ReportModelProgress['phase'], 'ready'>, ReportProgressStep> = {
      checking: step('current', 'Checking the analysis files'),
      acquiring: step('current', 'Downloading the analysis files', 'Needed before reading starts'),
      interrupted: step('waiting', 'Download interrupted', op?.retry_scheduled ? 'The app keeps trying by itself'
        : op?.transfer_issue === 'disk_space' ? 'Free some space, then select Resume download.' : 'Select Resume download to try again.'),
      paused: step('waiting', paused ? 'Download paused' : 'Analysis files', 'Select Resume download below.'),
      missing: step('waiting', 'Get the analysis files', 'Review the download below.'),
      installed: step('waiting', 'Prepare the analysis files', 'Select Prepare files to continue.'),
      unavailable: step('waiting', 'Analysis files unavailable', 'Check the file status below.'),
    };
    steps.files = states[files.phase];
    if (uncertain) {
      steps.files.detail = undefined;
      footer.title = '';
    }
    if (bytes) meter = { label: bytes };
    return { heading, steps, meter, footer, liveStatus: heading ?? steps.files.label };
  }
  if (uncertain && paused) footer.title = '';
  steps.files = step('done', 'Analysis files ready');
  if (!current) {
    const label = kind === 'denied' ? 'Check your access to this report' : kind === 'error'
      ? 'Couldn’t check progress' : 'Waiting for processing status';
    steps.scan = step('waiting', label);
    return { heading, steps, meter: { label }, footer, liveStatus: label };
  }
  const read = current.assessed + current.partly_read;
  const partial = current.partly_read ? `${n(current.partly_read)} partly read` : '';
  const skipped = current.unreadable ? `${n(current.unreadable)} couldn’t be read` : '';
  const details = [partial, skipped].filter(Boolean).join(' · ');
  if (!current.scan_complete) {
    steps.scan = step(paused ? 'waiting' : 'current', paused ? 'Fan messages found so far' : 'Finding your fan messages', `${n(current.discovered)} found so far`);
    if (current.running || read || current.unreadable) {
      steps.read = step(current.running ? 'current' : 'waiting', 'Reading each message',
        [`${n(current.assessed)} read so far`, details].filter(Boolean).join(' · '));
    }
    return { heading, steps, meter: { value: n(read), label: 'messages read so far', hint: 'The total shows once every message is found' },
      footer, liveStatus: heading ?? steps.scan.label };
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
    [partial, skipped && `${skipped} and don’t count`].filter(Boolean).join(' · '))
    : step(current.running ? 'current' : 'waiting', paused ? 'Messages read so far'
      : current.running ? 'Reading each message' : 'Waiting to read the next message', outcomes);
  if (terminal) {
    steps.finish = complete ? step('done', 'Full report ready')
      : !current.current_publication_id ? step('current', 'Finishing your report', 'Checking quotes against your messages')
      : step('waiting', 'Waiting for the saved report');
    if (paused && !complete) steps.finish = step('waiting', 'Report so far');
    if (steps.finish.status === 'current') footer.title = 'Your report opens here by itself';
  } else if (!paused && minutes !== null) {
    footer.title = `About ${n(minutes)} ${minutes === 1 ? 'minute' : 'minutes'} left`;
    footer.detail = 'Based on the last 15 minutes of reading';
    footer.estimated = true;
  } else if (current.mode === 'enabled' && current.discovered - processed >= 500) {
    footer.detail = lostEstimate ? 'Time left shows again once the app has measured its speed.'
      : 'Time left shows once the app has measured its speed.';
  }
  return { heading, steps, meter, footer, liveStatus: heading ?? (terminal ? steps.finish.label : steps.read.label) };
}
