export const savedDataUrl: string;
export const expiredAccessTitle: string;
export const expiredAccessDescription: string;
export const savedDataLinkText: string;
export function savedDataEntry(signal?: AbortSignal, request?: typeof fetch): Promise<'authorization-expired' | 'available' | 'unavailable' | 'unknown'>;
export function followSavedEntry(receive: (result: Awaited<ReturnType<typeof savedDataEntry>>) => void): () => void;

export function receiveSavedEntry(data: string): void;
export function invalidateSavedEntry(): void;
