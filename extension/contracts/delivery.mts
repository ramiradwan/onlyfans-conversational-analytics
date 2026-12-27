const historyErrors = [
  'history_unavailable', 'unsupported_revision', 'identity_required',
  'history_dependency_wait', 'software_update_required',
] as const;
const startupErrors = ['startup_failed', 'local_service_unavailable', 'local_service_timeout', 'incompatible_ingestion_storage'] as const;
const transportStates = ['authenticated', 'authenticating', 'disconnected'] as const;

export type HistoryError = typeof historyErrors[number];
export type StartupError = typeof startupErrors[number];
export type TransportState = typeof transportStates[number];

export function historyError(value: unknown): HistoryError | null {
  return historyErrors.find(code => code === value) ?? null;
}

// A deliberate pause is visible locally but is not a companion failure.
export function localHistoryError(value: unknown): HistoryError | 'operator_paused' | null {
  return value === 'operator_paused' ? value : historyError(value);
}

export function startupError(value: unknown): StartupError | null {
  return startupErrors.find(code => code === value) ?? null;
}

export function transportState(value: unknown): TransportState {
  return transportStates.find(state => state === value) ?? 'disconnected';
}
