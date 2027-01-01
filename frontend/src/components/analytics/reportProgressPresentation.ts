import { formatFileSize } from '../../analytics/formatAnalytics';
import type { useRecurringReport } from '../../hooks/useRecurringReport';
import type { ReportModelProgress } from '../../services/nlpDependenciesApi';
import type { Failure } from '../../services/startupCopy';

export interface ReportProgress {
  title: string;
  failure?: Failure;
  detail?: string;
  total?: number;
  processed?: number;
  estimate?: string;
  complete?: boolean;
}

const n = new Intl.NumberFormat().format;

export function reportProgressPresentation(files: ReportModelProgress, observation: ReturnType<typeof useRecurringReport>, uncertain = false): ReportProgress {
  const { current, complete, kind, minutes } = observation;
  if (!current) return kind === 'denied' || kind === 'error'
    ? { title: '', failure: { missing: 'progress', recovery: kind === 'denied' ? 'none' : 'invalid' } }
    : { title: 'Checking report progress…' };
  const paused = current.mode === 'paused';
  if (files.phase !== 'ready') {
    const op = files.operation;
    const bytes = op?.saved_bytes == null ? undefined : op.total_bytes == null
      ? formatFileSize(op.saved_bytes) + ' saved' : formatFileSize(op.saved_bytes) + ' of ' + formatFileSize(op.total_bytes) + ' saved';
    const states: Record<Exclude<ReportModelProgress['phase'], 'ready'>, ReportProgress> = {
      checking: { title: 'Checking the analysis files' },
      acquiring: { title: 'Downloading the analysis files', detail: bytes },
      interrupted: { title: 'Download interrupted', detail: op?.transfer_issue === 'disk_space' ? 'Free some space to continue.'
        : op?.retry_scheduled ? 'Waiting for a connection…' : 'The download couldn’t finish.' },
      paused: { title: 'Download paused', detail: bytes ?? 'Select Resume below.' },
      missing: { title: 'Get the analysis files' },
      installed: { title: 'Set up your report' },
      unavailable: { title: 'Waiting for download details' },
    };
    const state = states[files.phase];
    return { title: paused ? 'Report paused' : state.title,
      detail: uncertain ? undefined : paused ? [state.title, state.detail].filter(Boolean).join(' · ') : state.detail };
  }
  const processed = current.assessed + current.partly_read + current.unreadable;
  const terminal = current.pending === 0 && current.running === 0;
  if (!current.scan_complete) return { title: paused ? 'Report paused' : 'Finding your fan messages',
    detail: n(current.discovered) + ' found so far · ' + n(current.assessed + current.partly_read) + ' read' };
  const title = complete ? 'Your report is ready' : paused ? 'Report paused' : terminal
    ? current.current_publication_id ? 'Waiting for the saved report' : 'Finishing your report'
    : current.running ? 'Reading each message' : 'Waiting to read the next message';
  const estimate = !paused && !terminal && minutes !== null
    ? 'About ' + n(minutes) + (minutes === 1 ? ' minute left' : ' minutes left') : undefined;
  return { title, total: current.discovered, processed, complete, estimate,
    detail: current.discovered === 0 ? 'No fan messages to check' : undefined };
}
