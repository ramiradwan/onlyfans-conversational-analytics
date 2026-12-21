interface Transport {
  stopped: boolean;
  reconnectAllowed: boolean;
  socket: Pick<WebSocket, 'readyState'> | null;
  session: unknown;
  heartbeatTimer: unknown;
  lastHeartbeatSentAt: number | null;
  reconnectTimer: unknown;
  syncRequired: boolean;
  outbox: { meta: {
    last_source_seq: number;
    acknowledged_source_seq: number;
    outbox_count: number;
    entity_counts: { chats: number; messages: number; coverage_evidence: number };
    pending_snapshot: unknown;
  } | null } | null;
}

interface Configuration {
  activeDocument: {
    config_revision: string;
    capture_policy: { rules: readonly { enabled: boolean; resource: string }[] };
  } | null;
  identity: { appliedConfigRevision: string | null };
  required: { revision: string } | null;
  configAuthTicket: unknown;
  refreshPromise: unknown;
  retryTimer: unknown;
  retryAttempt: number;
  lastFailure: { code: string } | null;
}

interface SnapshotSources {
  agentRuntime: { transport: Transport | null; configuration: Configuration | null };
  chromeApi: Pick<typeof chrome, 'alarms' | 'storage'>;
  consentController: { status(): Promise<{ consent: { mode: string }; phase: string; preview: unknown }> };
  companionClient: {
    diagnosticEvents: readonly { at: number; event: string }[];
    credentialRotation: { attempts: number; completed: number; failure: unknown };
  };
  captureDiagnostics: { snapshot(): Record<string, number> };
  getWorkerInstanceId: () => string | null;
  alarmName?: string;
}

interface RecoveryStorage {
  companion_recovery_v1?: { attempts: number; next_attempt_at: number };
}

export async function readAgentDiagnosticSnapshot({
  agentRuntime, chromeApi, consentController, companionClient, captureDiagnostics, getWorkerInstanceId,
  alarmName = 'ofca-agent-reconcile',
}: SnapshotSources) {
  const transport = agentRuntime.transport;
  const durableMeta = transport?.outbox?.meta ?? null;
  const rules = agentRuntime.configuration?.activeDocument?.capture_policy?.rules ?? [];
  const alarm = await chromeApi.alarms.get(alarmName);
  const consent = await consentController.status();
  const { companion_recovery_v1: recovery } = await chromeApi.storage.local.get<RecoveryStorage>(['companion_recovery_v1']);
  return {
    capturedAt: Date.now(),
    workerInstanceId: getWorkerInstanceId(),
    consentMode: consent.consent.mode,
    capturePhase: consent.phase,
    runtimeReady: transport !== null,
    transportStopped: transport?.stopped ?? null,
    reconnectAllowed: transport?.reconnectAllowed ?? null,
    socketOpen: transport?.socket?.readyState === WebSocket.OPEN,
    sessionBound: transport?.session !== null && transport?.session !== undefined,
    heartbeatTimerPresent: transport?.heartbeatTimer !== null && transport?.heartbeatTimer !== undefined,
    lastHeartbeatSentAt: transport?.lastHeartbeatSentAt === null || transport?.lastHeartbeatSentAt === undefined
      ? null : Math.round(performance.timeOrigin + transport.lastHeartbeatSentAt),
    reconnectTimerPresent: transport?.reconnectTimer !== null && transport?.reconnectTimer !== undefined,
    connectionEvents: companionClient.diagnosticEvents,
    credentialRotation: companionClient.credentialRotation,
    configuration: {
      documentPresent: agentRuntime.configuration?.activeDocument != null,
      bundled: agentRuntime.configuration?.activeDocument?.config_revision === 'bundled-safe-2',
      applied: agentRuntime.configuration?.identity?.appliedConfigRevision != null,
      required: agentRuntime.configuration?.required?.revision != null,
      revisionsMatch: agentRuntime.configuration?.required?.revision != null
        ? agentRuntime.configuration.required.revision === agentRuntime.configuration.identity?.appliedConfigRevision : null,
      authorized: agentRuntime.configuration?.configAuthTicket != null,
      refreshPending: agentRuntime.configuration?.refreshPromise != null,
      retryScheduled: agentRuntime.configuration?.retryTimer != null,
      retryAttempt: agentRuntime.configuration?.retryAttempt ?? null,
      failureCode: agentRuntime.configuration?.lastFailure?.code ?? null,
    },
    recoveryAttempts: recovery?.attempts ?? null,
    recoveryNextAttemptInMs: recovery === undefined ? null
      : Math.max(0, recovery.next_attempt_at - Date.now()),
    syncRequired: transport?.syncRequired ?? null,
    appliedConfigRevision: agentRuntime.configuration?.activeDocument?.config_revision ?? null,
    enabledResources: rules.filter((rule) => rule.enabled === true).map((rule) => rule.resource).sort(),
    reconcileAlarm: alarm === undefined ? null : {
      name: alarm.name,
      scheduledTime: alarm.scheduledTime,
      periodInMinutes: alarm.periodInMinutes ?? null,
    },
    drops: captureDiagnostics.snapshot(),
    preview: consent.preview,
    outbox: durableMeta === null ? null : {
      lastSourceSeq: durableMeta.last_source_seq,
      acknowledgedSourceSeq: durableMeta.acknowledged_source_seq,
      pendingEntries: durableMeta.outbox_count,
      chatCount: durableMeta.entity_counts.chats,
      messageCount: durableMeta.entity_counts.messages,
      coverageEvidenceCount: durableMeta.entity_counts.coverage_evidence,
      pendingSnapshot: durableMeta.pending_snapshot !== null,
    },
  };
}
