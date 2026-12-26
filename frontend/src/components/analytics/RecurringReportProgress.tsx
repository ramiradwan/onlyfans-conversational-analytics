import { Button, ButtonBase } from '@mui/material';
import { useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from 'react';

import { useQuietReturn } from '../../hooks/useStartupMessage';
import { startupCopy } from '../../services/startupCopy';
import { VisuallyHidden } from '../ui';
import { ResultSlot } from '../ui/ResultSlot';
import { WaitingWords } from '../ui/StartupStatus';
import './RecurringReportProgress.css';

const stepOrder = ['unlock', 'files', 'scan', 'read', 'finish'] as const;
const number = new Intl.NumberFormat();
const reorderInterval = 4000;

export type ReportProgressStepId = (typeof stepOrder)[number];
export type ReportProgressStep = {
  status: 'done' | 'current' | 'next' | 'waiting';
  label: string;
  detail?: string;
};

export type ReportProgressFinding = {
  id: string;
  phrase: string;
  supporters: number;
};

export type RecurringReportProgressProps = {
  renewing?: boolean;
  scope: string;
  liveStatus: string;
  heading?: string;
  steps: Record<ReportProgressStepId, ReportProgressStep>;
  meter: {
    label: string;
    value?: string;
    hint?: string;
    progress?: { now: number; total: number; label: string; valueText?: string };
  };
  findings: readonly ReportProgressFinding[];
  totalFindings?: number;
  findingSummary?: string;
  onOpenPhrase: (id: string) => void;
  onShowAll?: () => void;
  footer?: { title: string; detail?: string; estimated?: boolean };
  recovery?: { label: string; run: () => void };
};

const stepPrefix = { done: 'Done', current: 'Now', next: 'Next', waiting: 'Waiting' };

function ReportMark({ complete }: { complete: boolean }) {
  return <div className="recurring-progress__mark" data-complete={complete} aria-hidden="true">
    <svg viewBox="0 0 40 40" width="40" height="40" focusable="false">
      <rect className="recurring-progress__sheet" x="7" y="5" width="22" height="30" rx="4" />
      <g className="recurring-progress__mark-lines">
        <rect x="11" y="12" width="14" height="3" rx="1.5" />
        <rect x="11" y="18.5" width="10" height="3" rx="1.5" opacity=".7" />
        <rect x="11" y="25" width="6" height="3" rx="1.5" opacity=".45" />
      </g>
      <path className="recurring-progress__spark" d="M32 4.5l1.5 3.5 3.5 1.5-3.5 1.5-1.5 3.5-1.5-3.5-3.5-1.5 3.5-1.5z" />
    </svg>
  </div>;
}

function StepIcon({ status }: { status: ReportProgressStep['status'] }) {
  return <svg viewBox="0 0 24 24" width="22" height="22" aria-hidden="true" focusable="false">
    {status === 'done' ? <path fill="currentColor"
      d="M12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2m-2 15-5-5 1.41-1.41L10 14.17l7.59-7.59L19 8z" />
      : status === 'waiting' ? <path fill="currentColor" d="M6 4h4v16H6zM14 4h4v16h-4z" />
        : <circle cx="12" cy="12" r={status === 'current' ? 8 : 7.5}
          fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round"
          strokeDasharray={status === 'current' ? '33.5 50.3' : undefined} />}
  </svg>;
}

function ProgressMeter({ meter }: { meter: RecurringReportProgressProps['meter'] }) {
  const progress = meter.progress && Number.isFinite(meter.progress.total) && meter.progress.total > 0
    && Number.isFinite(meter.progress.now) && meter.progress.now >= 0 && meter.progress.now <= meter.progress.total
    ? meter.progress : null;
  const percent = progress ? progress.now / progress.total * 100 : null;
  const value = meter.value ?? (percent === null ? null : `${number.format(Math.floor(percent))}%`);
  return <div className="recurring-progress__meter">
    <div className="recurring-progress__meter-summary" data-has-value={value !== null}>
      {value !== null && <strong>{value}</strong>}
      <span>{meter.label}</span>
    </div>
    <div className="recurring-progress__meter-track-slot">
      {progress && <div className="recurring-progress__meter-track" role="progressbar"
        aria-label={progress.label} aria-valuemin={0} aria-valuemax={progress.total} aria-valuenow={progress.now}
        aria-valuetext={progress.valueText}>
        <span style={{ transform: `scaleX(${progress.now / progress.total})` }} />
      </div>}
    </div>
    {meter.hint && <p className="recurring-progress__meter-hint">{meter.hint}</p>}
  </div>;
}

function sameOrder(left: readonly string[], right: readonly string[]) {
  return left.length === right.length && left.every((id, index) => id === right[index]);
}

function steppedMaximum(count: number) {
  let base = 1;
  while (count >= 5 * base) {
    if (count < 10 * base) return 10 * base;
    if (count < 20 * base) return 20 * base;
    base *= 10;
  }
  return 5 * base;
}

function EarlyFindings({ findings, totalFindings, findingSummary, onOpenPhrase, onShowAll }:
  Pick<RecurringReportProgressProps, 'findings' | 'totalFindings' | 'findingSummary' | 'onOpenPhrase' | 'onShowAll'>) {
  const [order, setOrder] = useState(() => findings.map(({ id }) => id));
  const [pointerInside, setPointerInside] = useState(false);
  const [focusInside, setFocusInside] = useState(false);
  const lastOrder = useRef(performance.now());
  const known = new Map(findings.map(finding => [finding.id, finding]));
  const availableOrder = [...order.filter(id => known.has(id)), ...findings.filter(({ id }) => !order.includes(id)).map(({ id }) => id)];
  const shown = availableOrder.slice(0, 4);
  const requestedOrder = useMemo(() => findings.map(({ id }) => id), [findings]);

  useEffect(() => {
    if (pointerInside || focusInside) return;
    if (sameOrder(order, requestedOrder)) return;
    const ready = () => {
      lastOrder.current = performance.now();
      setOrder(requestedOrder);
    };
    const elapsed = performance.now() - lastOrder.current;
    if (elapsed < reorderInterval) {
      const timer = setTimeout(ready, reorderInterval - elapsed);
      return () => clearTimeout(timer);
    }
    ready();
  }, [order, pointerInside, focusInside, requestedOrder]);

  const panel = useRef<HTMLElement>(null);
  const focused = useRef<EventTarget | null>(null);
  const rowList = useRef<HTMLOListElement>(null);
  const priorPositions = useRef(new Map<string, number>());
  const shownKey = JSON.stringify(shown);
  useLayoutEffect(() => {
    if (focused.current instanceof Node && !panel.current?.contains(focused.current)) {
      focused.current = null;
      if (document.activeElement === document.body) panel.current?.focus();
      else setFocusInside(false);
    }
    const reduceMotion = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;
    const positions = new Map<string, number>();
    for (const row of rowList.current?.querySelectorAll<HTMLLIElement>('[data-finding-id]') ?? []) {
      const id = row.dataset.findingId!;
      const top = row.offsetTop;
      const before = priorPositions.current.get(id);
      positions.set(id, top);
      if (!reduceMotion && before !== undefined && before !== top) {
        row.animate?.([{ transform: `translateY(${before - top}px)` }, { transform: 'translateY(0)' }],
          { duration: 180, easing: 'cubic-bezier(.2, 0, 0, 1)' });
      }
    }
    priorPositions.current = positions;
  }, [shownKey]);

  const count = totalFindings ?? findings.length;
  const maximum = steppedMaximum(findings.reduce((max, row) => Math.max(max, row.supporters), 0));
  return <section className="recurring-progress__early" aria-label="Early results" ref={panel} tabIndex={-1}
    onPointerEnter={() => setPointerInside(true)} onPointerLeave={() => setPointerInside(false)}
    onFocusCapture={event => { focused.current = event.target; setFocusInside(true); }}
    onBlurCapture={event => {
      if (!(event.relatedTarget instanceof Node) || !event.currentTarget.contains(event.relatedTarget)) {
        focused.current = null;
        setFocusInside(false);
      }
    }}>
    <div className="recurring-progress__early-heading">
      <h3>Early results</h3>
      <p>{findingSummary ?? (shown.length > 0 ? 'Each fan counts once per phrase. Counts can still change.'
        : 'Phrases show here once two fans have used the same one.')}</p>
    </div>
    {shown.length > 0 ? <ol className="recurring-progress__findings" aria-label="Phrases" ref={rowList}>
      {shown.map(id => {
        const finding = known.get(id)!;
        const supporters = `${number.format(finding.supporters)} ${finding.supporters === 1 ? 'fan' : 'fans'}`;
        return <li key={id} data-finding-id={id} className="recurring-progress__finding">
          <ButtonBase data-result-key={finding.phrase} className="recurring-progress__finding-link" onClick={() => onOpenPhrase(id)}>
            <span className="recurring-progress__phrase" title={finding.phrase}>“{finding.phrase}”</span>
            <span className="recurring-progress__finding-bar" aria-hidden="true">
              <span style={{ width: `${finding.supporters / maximum * 100}%` }} />
            </span>
            <span className="recurring-progress__finding-end">
              {supporters}
              <svg width="12" height="12" viewBox="0 0 12 12" aria-hidden="true" focusable="false">
                <path d="m4 2 4 4-4 4" fill="none" stroke="currentColor" strokeWidth="1.5" />
              </svg>
            </span>
          </ButtonBase>
        </li>;
      })}
    </ol> : null}
    {onShowAll && shown.length > 0 && <div className="recurring-progress__more">
      <Button className="recurring-progress__action" onClick={onShowAll}>
        {count === 1 ? 'Open report so far' : `Show all ${number.format(count)} so far`}
      </Button>
    </div>}
  </section>;
}

export function RecurringReportProgressCard({ renewing = false, scope, liveStatus, heading, steps, meter, findings, totalFindings, findingSummary,
  onOpenPhrase, onShowAll, footer, recovery }: RecurringReportProgressProps) {
  const title = useId();
  const ready = steps.files.status === 'done' && steps.unlock.status === 'done';
  const currentStep = stepOrder.find(id => steps[id].status === 'current');
  const live = useQuietReturn(renewing, liveStatus);
  return <section className="recurring-progress" aria-labelledby={title} data-journey-state="textanalysis.report_progress">
    <VisuallyHidden role="status" aria-live={live}>{!renewing && liveStatus}</VisuallyHidden>
    <header className="recurring-progress__header">
      <ReportMark complete={steps.finish.status === 'done'} />
      <div>
        <h2 id={title}>{heading ?? 'Making your full report'}</h2>
        <p>The app reads your saved fan messages. Open any phrase to read it in context.</p>
      </div>
    </header>
    <div>
      <WaitingWords renewing={renewing}>{startupCopy.report.starting}</WaitingWords>
      <ResultSlot empty={renewing}><ProgressMeter meter={meter} /></ResultSlot>
    </div>
    <ResultSlot empty={renewing}><div className="recurring-progress__body">
      <ol className="recurring-progress__steps" aria-label="Progress">
        {stepOrder.map(id => {
          if (id === 'unlock' && ready) return null;
          const step = ready && id === 'files' ? { ...steps.files, label: 'Ready', detail: undefined } : steps[id];
          return <li key={id} data-state={step.status} data-step={id}
            aria-current={id === currentStep ? 'step' : undefined}>
            <span className="recurring-progress__step-icon"><StepIcon status={step.status} /></span>
            <div className="recurring-progress__step-copy">
              <span><VisuallyHidden>{stepPrefix[step.status]}: </VisuallyHidden>{step.label}</span>
              <p>{step.detail}</p>
            </div>
          </li>;
        })}
      </ol>
      <EarlyFindings key={scope} findings={findings} totalFindings={totalFindings} findingSummary={findingSummary}
        onOpenPhrase={onOpenPhrase} onShowAll={onShowAll} />
    </div></ResultSlot>
    <ResultSlot empty={renewing}><footer className="recurring-progress__footer" data-empty={footer?.title === '' && !recovery || undefined}>
      <div>
        <strong>
          {footer?.estimated && <svg width="20" height="20" viewBox="0 0 24 24" aria-hidden="true" focusable="false">
            <path d="M12 3a9 9 0 1 1 0 18 9 9 0 0 1 0-18Zm0 4v5l3 2" fill="none"
              stroke="currentColor" strokeWidth="2" strokeLinecap="round" />
          </svg>}
          {footer?.title ?? 'This updates by itself'}
        </strong>
        <p>{footer?.detail}</p>
      </div>
      <div>
        <p>{footer?.title !== '' && 'You can use the rest of the app meanwhile'}</p>
        {recovery && <Button className="recurring-progress__action" onClick={recovery.run}>{recovery.label}</Button>}
      </div>
    </footer></ResultSlot>
  </section>;
}
