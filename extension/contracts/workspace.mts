import { exact, isTask, type Task, UUID } from '../../shared/browser-tasks/wire.mts';
import { isRecord, oneOf } from './values.mts';

// Drafts describe the setup page only. Capture and mode changes always require
// independently recorded evidence and consent.
export interface DraftScope {
  scope_id: string;
  disclosure_bundle_id: string;
}
export interface WorkspaceScope {
  journey_id: string;
  draft_scope: DraftScope;
}
export interface WorkspaceChoice {
  mode: 'preview' | 'full';
  stage: 'review' | 'access';
}
export interface WorkspaceDraft {
  terms_checked: boolean;
  risk_checked: boolean;
  choice: WorkspaceChoice | null;
}
export interface WorkspaceRecord extends WorkspaceScope {
  version: 1;
  route: 'extension';
  draft: WorkspaceDraft;
}
export interface FullReviewIntent extends WorkspaceScope {
  request_id: string;
}
export interface AdmittedBrowserTask {
  task: Task;
  draft_scope: DraftScope;
}
export interface WorkspaceSnapshot {
  generation: number;
  record: WorkspaceRecord;
  browser_task: AdmittedBrowserTask | null;
  desktop_adopted: boolean;
  full_review_intent: FullReviewIntent | null;
}

export function isId(value: unknown): value is string {
  return typeof value === 'string' && UUID.test(value);
}

export function isDigest(value: unknown): value is string {
  return typeof value === 'string' && /^[a-f0-9]{64}$/u.test(value);
}

export function isDraftScope(value: unknown): value is DraftScope {
  return exact(value, ['scope_id', 'disclosure_bundle_id'])
    && isId(value.scope_id) && isDigest(value.disclosure_bundle_id);
}

export function isSameDraftScope(left: DraftScope, right: DraftScope) {
  return left.scope_id === right.scope_id && left.disclosure_bundle_id === right.disclosure_bundle_id;
}

export function isWorkspaceScope(value: unknown): value is WorkspaceScope {
  return isRecord(value) && isId(value.journey_id) && isDraftScope(value.draft_scope);
}

export function isSameWorkspaceScope(left: unknown, right: unknown) {
  return isWorkspaceScope(left) && isWorkspaceScope(right) && left.journey_id === right.journey_id
    && isSameDraftScope(left.draft_scope, right.draft_scope);
}

export function isWorkspaceChoice(value: unknown): value is WorkspaceChoice {
  return exact(value, ['mode', 'stage']) && oneOf(value.mode, ['full', 'preview']) && oneOf(value.stage, ['review', 'access']);
}

export function isWorkspaceDraft(value: unknown): value is WorkspaceDraft {
  return exact(value, ['terms_checked', 'risk_checked', 'choice'])
    && typeof value.terms_checked === 'boolean' && typeof value.risk_checked === 'boolean'
    && (value.choice === null || isWorkspaceChoice(value.choice));
}

export function isWorkspaceRecord(value: unknown): value is WorkspaceRecord {
  return exact(value, ['version', 'journey_id', 'route', 'draft_scope', 'draft'])
    && value.version === 1 && value.route === 'extension' && isWorkspaceScope(value) && isWorkspaceDraft(value.draft);
}

export function isAdmittedBrowserTask(value: unknown, now = Date.now()): value is AdmittedBrowserTask {
  return exact(value, ['task', 'draft_scope']) && isTask(value.task)
    && oneOf(value.task.purpose, ['browser.access', 'browser.identity'])
    && oneOf(value.task.state, ['pending', 'accepted', 'outcome_unknown'])
    && value.task.expires_at * 1000 > now && isDraftScope(value.draft_scope);
}

export function isFullReviewIntent(value: unknown): value is FullReviewIntent {
  return exact(value, ['request_id', 'journey_id', 'draft_scope']) && isId(value.request_id) && isWorkspaceScope(value);
}

export function isGeneration(value: unknown): value is number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value > 0;
}

export function isWorkspaceSnapshot(value: unknown): value is WorkspaceSnapshot {
  if (!exact(value, ['generation', 'record', 'browser_task', 'desktop_adopted', 'full_review_intent'])
    || !isGeneration(value.generation) || !isWorkspaceRecord(value.record) || typeof value.desktop_adopted !== 'boolean') return false;
  const { browser_task, full_review_intent, record } = value;
  return (browser_task === null || isAdmittedBrowserTask(browser_task)
    && browser_task.task.journey_id === record.journey_id && isSameDraftScope(browser_task.draft_scope, record.draft_scope))
    && (full_review_intent === null || isFullReviewIntent(full_review_intent) && isSameWorkspaceScope(full_review_intent, record));
}
