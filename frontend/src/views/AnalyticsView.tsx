import { Stack, Typography } from '@mui/material';
import { type ReactNode, useCallback, useEffect, useMemo, useState } from 'react';
import type { FindingsScope } from '../analytics/findingsPublication';
import type { PaidInsightsCapability, RecurringMentionsClient } from '../analytics/recurringMentions';
import { moduleEngineAcquisitionApi, previewEngineAcquisitionApi } from '../api/engineAcquisition';
import { AnalyticsPresentation } from '../components/analytics';
import { ConversationQuestions } from '../components/analytics/ConversationQuestions';
import { PaidRecurringReport } from '../components/analytics/PaidRecurringReport';
import { RecurringMentionsAcquisition } from '../components/analytics/RecurringMentionsAcquisition';
import { RecurringMentionsReport } from '../components/analytics/RecurringMentionsReport';
import { TaskFindings } from '../components/analytics/TaskFindings';
import { TextAnalysisPreviews } from '../components/analytics/TextAnalysisPreviews';
import { ModelDownloadControls } from '../components/NlpDependencyControls';
import { TextAnalysisExecutionControls } from '../components/TextAnalysisExecutionControls';
import { Panel, SectionHeader } from '../components/ui';
import { StartupStatus } from '../components/ui/StartupStatus';
import { useFindingsScope, useRecurringAccess } from '../hooks/useRecurringReport';
import { useReportReset, useStartupMessage, useStartupState } from '../hooks/useStartupMessage';
import type { ReportModelProgress } from '../services/nlpDependenciesApi';
import { analyticsStoreActions, awaitsPublication, useAnalyticsStore } from '../store/analyticsStore';
import { createFindingsPresentation } from '../store/findingsStore';

const findingsPresentation = createFindingsPresentation();

// Keep setup controls and their focus mounted across a later interruption.
function AfterAnalyticsOpen({ children, fallback }: { children: ReactNode; fallback?: ReactNode }) {
  const state = useStartupState('findings');
  const opening = state && state !== 'ready';
  const [opened, setOpened] = useState(!opening);
  if (!opened && !opening) setOpened(true);
  return opened ? children : fallback ?? null;
}

function CheckingAccess({ pending = false }) {
  return <Typography variant="body2" role="status">{pending ? 'Checking report access…' : 'Waiting for report access…'}</Typography>;
}

function RecurringWorkspace({ account, scope, client, access, checkAccess, selection, baseline, uncertain, notifyAccess = checkAccess }: {
  uncertain?: boolean;
  notifyAccess?: () => void;
  account: string; scope: string; client: RecurringMentionsClient; access: PaidInsightsCapability;
  checkAccess: () => void; selection: { current: string | null }; baseline: FindingsScope | null;
}) {
  const [files, setFiles] = useState<ReportModelProgress>({ phase: 'checking', operation: null });
  // Keep the report above setup so changes to the controls leave it in place.
  const opening = useStartupMessage('report');
  const [shown, setShown] = useState(!access.can_process || Boolean(opening));
  if (!shown && !access.can_process) setShown(true);
  const show = useCallback(() => setShown(true), []);
  useEffect(() => {
    const timer = setTimeout(show, 4000);
    return () => clearTimeout(timer);
  }, [show]);
  const [enrollment, setEnrollment] = useState(0);
  // Status lines set their content visible, which shows through a hidden parent.
  return (
    <Stack spacing={2} sx={shown || opening ? undefined : { visibility: 'hidden', '& [data-region-content]': { visibility: 'hidden' } }}>
      {access.can_process ? <Stack spacing={2} sx={{ maxWidth: 840, alignSelf: 'center',
        width: 'calc(100% + var(--recurring-report-gutter, 0px) + var(--recurring-report-gutter, 0px))' }}>
        <header><Typography variant="h6" component="h2">Recurring mentions</Typography>
          <Typography variant="body2" color="text.secondary">Exact phrases that two or more fans used in messages to you.</Typography></header>
        <PaidRecurringReport account={account} scope={scope} profile={access.profile_sha256}
          client={client} files={files} uncertain={uncertain} checkAccess={checkAccess} onReady={show} wake={enrollment} />
      </Stack> : <Panel component="section" aria-label="Recurring mentions">
        <SectionHeader title="Recurring mentions" summary="Exact phrases that two or more fans used in messages to you." />
      </Panel>}
      <AfterAnalyticsOpen fallback={!access.can_process && opening && <StartupStatus message={opening} />}>
        {!access.can_process && <RecurringMentionsReport account={account} baseline={baseline} client={client} selection={selection} onRefreshBaseline={analyticsStoreActions.refreshFindings} />}
        {uncertain ? <CheckingAccess /> : <>
        <ModelDownloadControls key={access.profile_sha256} account={account} preferredProfile={access.profile_sha256} onReportProgress={setFiles} />
        <RecurringMentionsAcquisition kind="preview" scope={scope} account={account} canAcquire={access.can_acquire_preview} acquired={access.can_preview}
          onAdopt={notifyAccess} />
        <TextAnalysisPreviews creatorAccountId={account} recurringProfile={access.profile_sha256} canPrepare={access.can_preview}
          onPreviewShown={notifyAccess} modelPrepared={files.phase === 'ready'} engineApi={access.can_process ? moduleEngineAcquisitionApi : previewEngineAcquisitionApi} />
        <RecurringMentionsAcquisition kind="paid" scope={scope} account={account} canAcquire={access.can_purchase} acquired={access.can_process}
          needsDownload={['missing', 'acquiring', 'paused', 'interrupted'].includes(files.phase)}
          onAdopt={notifyAccess} />
        {access.can_process && <TextAnalysisExecutionControls creatorAccountId={account} preferredProfile={access.profile_sha256} modelPrepared={files.phase === 'ready'}
          onEnrollmentChange={() => setEnrollment(value => value + 1)} />}
        </>}
      </AfterAnalyticsOpen>
    </Stack>
  );
}

export default function AnalyticsView() {
  const { account, scope, client, access, checkAccess, notifyAccess, uncertain, pending } = useRecurringAccess();
  const selection = useMemo(() => ({ current: null as string | null }), [scope]);
  useReportReset(() => { selection.current = null; });
  const state = useAnalyticsStore(store => store.state);
  const dateRange = useAnalyticsStore(store => store.dateRange);
  const diskFull = useAnalyticsStore(store => store.diskFull);
  const baseline = useFindingsScope();
  const publicationFailed = useAnalyticsStore(store => store.publicationFailed);
  const publicationPending = useAnalyticsStore(awaitsPublication);
  return (
    <AnalyticsPresentation
      questions={<ConversationQuestions />}
      findings={<><TaskFindings publicationFailed={publicationFailed} publicationPending={publicationPending} baseline={baseline} presentation={findingsPresentation} onRefreshBaseline={analyticsStoreActions.refreshFindings} />
        {!access && uncertain && <CheckingAccess />}
        {!access && !uncertain && !pending && <AfterAnalyticsOpen key={scope}><TextAnalysisPreviews creatorAccountId={account} /></AfterAnalyticsOpen>}</>}
      checkingAccess={pending}
      recurringMentions={pending || !access && uncertain ? <CheckingAccess pending={pending} /> : access && account && <RecurringWorkspace key={JSON.stringify([scope, access.profile_sha256])}
        account={account} scope={scope} client={client} access={access} checkAccess={checkAccess}
        selection={selection} baseline={baseline} uncertain={uncertain} notifyAccess={notifyAccess} />}
      wideRecurringReport={access?.can_process === true}
      state={state}
      dateRange={dateRange}
      diskFull={diskFull}
      onDateRangeChange={(range) => void analyticsStoreActions.setDateRange(range)}
      onRetry={() => void analyticsStoreActions.refresh()}
    />
  );
}
