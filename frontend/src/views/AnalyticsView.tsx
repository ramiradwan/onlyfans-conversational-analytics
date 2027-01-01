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
import { ReportSign } from '../components/analytics/ReportSign';
import { TaskFindings } from '../components/analytics/TaskFindings';
import { TextAnalysisPreviews } from '../components/analytics/TextAnalysisPreviews';
import { ModelDownloadControls } from '../components/NlpDependencyControls';
import { TextAnalysisExecutionControls } from '../components/TextAnalysisExecutionControls';
import { Missing } from '../components/ui/Missing';
import { ReadShape } from '../components/ui/ReadShape';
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
  if (pending) return <Typography variant="body2" role="status">Checking report access…</Typography>;
  const failure = { missing: 'report', recovery: 'invalid' } as const;
  return <><ReportSign failure={failure} /><Missing failure={failure}><ReadShape kind="text" width="70%" /></Missing></>;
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
      {access.can_process &&
        <PaidRecurringReport account={account} scope={scope} profile={access.profile_sha256}
          client={client} files={files} uncertain={uncertain} checkAccess={checkAccess} onReady={show} wake={enrollment} />}
      <AfterAnalyticsOpen fallback={!access.can_process && opening && (typeof opening === 'string' ? <StartupStatus message={opening} /> :
        <><ReportSign failure={opening} /><Missing failure={opening}><ReadShape kind="text" width="70%" /></Missing></>)}>
        {!access.can_process && <RecurringMentionsReport account={account} baseline={baseline} progressLost={uncertain} client={client} selection={selection} onRefreshBaseline={analyticsStoreActions.refreshFindings} />}
        {!uncertain && <>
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
  const publicationFailure = useAnalyticsStore(store => store.publicationFailure);
  const publicationPending = useAnalyticsStore(awaitsPublication);
  const publicationBuilding = useAnalyticsStore(store => store.publicationStatus === 'building');
  return (
    <AnalyticsPresentation
      questions={<ConversationQuestions />}
      findings={<><TaskFindings publicationFailure={publicationFailure} publicationPending={publicationPending} publicationBuilding={publicationBuilding} baseline={baseline} presentation={findingsPresentation} />
        {!access && uncertain && <TextAnalysisPreviews creatorAccountId={account} accessUnknown />}
        {!access && !uncertain && !pending && <AfterAnalyticsOpen key={scope}><TextAnalysisPreviews creatorAccountId={account} /></AfterAnalyticsOpen>}</>}
      checkingAccess={pending}
      recurringMentions={pending || !access && uncertain ? <CheckingAccess pending={pending} /> : access && account && <RecurringWorkspace key={JSON.stringify([scope, access.profile_sha256])}
        account={account} scope={scope} client={client} access={access} checkAccess={checkAccess}
        selection={selection} baseline={baseline} uncertain={uncertain} notifyAccess={notifyAccess} />}
      state={state}
      dateRange={dateRange}
      diskFull={diskFull}
      onDateRangeChange={(range) => void analyticsStoreActions.setDateRange(range)}
    />
  );
}
