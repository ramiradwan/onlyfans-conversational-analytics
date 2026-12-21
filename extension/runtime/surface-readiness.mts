import { exact, UUID } from '../../shared/browser-tasks/wire.mts';

export const READINESS_REQUEST = 'readiness.v1';
export const READINESS_RESPONSE = 'analysis_readiness.v1';

export type Readiness = {
  commercial_authority: 'required' | 'active' | 'unavailable';
  analysis_admission: 'blocked' | 'admitted';
};
export type ReadinessRequest = { type: typeof READINESS_REQUEST; request_id: string };
export type ReadinessResponse = Readiness & { type: typeof READINESS_RESPONSE; request_id: string };

export function isReadinessRequest(value: unknown): value is ReadinessRequest {
  return exact(value, ['type', 'request_id']) && value.type === READINESS_REQUEST
    && typeof value.request_id === 'string' && UUID.test(value.request_id);
}

export function isReadiness(value: unknown): value is Readiness {
  return !!value && typeof value === 'object'
    && 'commercial_authority' in value && typeof value.commercial_authority === 'string'
    && 'analysis_admission' in value && typeof value.analysis_admission === 'string'
    && ['required', 'active', 'unavailable'].includes(value.commercial_authority)
    && ['blocked', 'admitted'].includes(value.analysis_admission)
    && (value.analysis_admission !== 'admitted' || value.commercial_authority === 'active');
}

export function isReadinessResponse(value: unknown): value is ReadinessResponse {
  return exact(value, ['type', 'request_id', 'commercial_authority', 'analysis_admission'])
    && value.type === READINESS_RESPONSE
    && typeof value.request_id === 'string' && UUID.test(value.request_id) && isReadiness(value);
}
