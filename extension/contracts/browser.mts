// Names shared by the worker and extension pages. Admission belongs to the worker.
export const PAIRING_PORT_NAME = 'ofca.companion.pairing';
export const PAIRING_STATES = [
  'unpaired', 'paired', 'pairing', 'compare', 'pairing_failed', 'desktop_not_ready', 'desktop_update_needed',
  'unavailable', 'setup_incomplete',
] as const;
export interface PairingState {
  state: typeof PAIRING_STATES[number];
  comparison_code: string | null;
}

export type CaptureControlOwner = 'desktop' | 'offline' | 'unknown';
export const UI_SNAPSHOT_MESSAGE_TYPE = 'ofca.ui.snapshot';
export const FOCUS_MESSAGE_TYPE = 'ofca.browser.focus';
export const UI_STATUS_MESSAGE_TYPE = 'ofca.ui.status';
export const UI_HISTORY_CHOICE_MESSAGE_TYPE = 'ofca.ui.history-choice';
export const UI_TRANSITION_MESSAGE_TYPE = 'ofca.ui.transition';
export const UI_CLEAR_PREVIEW_MESSAGE_TYPE = 'ofca.ui.clear-preview';
export const UI_DELETE_LOCAL_DATA_MESSAGE_TYPE = 'ofca.ui.delete-local-data';
export const UI_RELOAD_TABS_MESSAGE_TYPE = 'ofca.ui.reload-tabs';
export const ONLYFANS_ORIGIN_PATTERN = 'https://onlyfans.com/*';

export const LEGAL_ACTIVATION_STATUS_MESSAGE_TYPE = 'ofca.legal-activation.status';
export const LEGAL_ACCEPT_TERMS_MESSAGE_TYPE = 'ofca.legal-activation.accept-terms';
export const LEGAL_ACKNOWLEDGE_RISK_MESSAGE_TYPE = 'ofca.legal-activation.acknowledge-risk';
export const LEGAL_ACTIVATE_SOFTWARE_MESSAGE_TYPE = 'ofca.legal-activation.activate-software';
export const LEGAL_CHOOSE_MODE_MESSAGE_TYPE = 'ofca.legal-activation.choose-mode';
export const LEGAL_AUDIT_EXPORT_MESSAGE_TYPE = 'ofca.legal-activation.audit-export';

export const OBSERVER_STATE_TYPE = 'ofca.observer.state';
export const OBSERVER_REOPEN_TYPE = 'ofca.ui.reopen-background-tab';

export const WORKSPACE_MESSAGE_TYPE = 'ofca.workspace.v1';

export const BROWSER_TASK_INSTANCE_KEY = 'browser_task_instance_v1';
export const BROWSER_TASK_ENTRY_KEY = 'browser_task_entry_v1';
export const BROWSER_TASK_ADOPTION_KEY = 'browser_task_adoption_v1';

export const DESKTOP_LINK_STORAGE_KEY = 'desktop_link_v1';

export const UI_OPEN_SURFACE_MESSAGE_TYPE = 'ofca.ui.open-surface';
export const DESKTOP_HANDOFF_WINDOW_KEY = 'desktop_handoff_window_v1';

export const WORKSPACE_STATE_KEY = 'onboarding_workspace_state_v3';
