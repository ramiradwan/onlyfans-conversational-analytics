import { createLiteralsClient } from '../src/analytics/literalsClient';
import type { LiteralsRequest } from '../src/analytics/literalsContract';
import { literalsResponse } from '../src/story-only/literalsFixtures';

function page<T>(total: number, offset: number, limit: number, item: (index: number) => T) {
  const items = Array.from({ length: Math.min(limit, total - offset) }, (_, index) => item(offset + index));
  return { offset, limit, total, has_more: offset + items.length < total, items };
}

/** Reads through the real client. Like the server, it refuses a chosen phrase or a later page without the normalization value. */
export function literalsServer() {
  const saved = { phrases: [2, 3], quotes: 1, normalization: '4' };
  function answer(request: LiteralsRequest) {
    const { row_offset, evidence_offset, subject_id, category_id, expected_normalization_sha256: expected } = request;
    const failure = (status: number, code: string) => Response.json({ detail: { code } }, { status });
    if ((subject_id !== null || row_offset || evidence_offset) && expected === null) return failure(422, 'analytics_findings_request_invalid');
    const normalization = `sha256:${saved.normalization.repeat(64)}`;
    if (expected !== null && expected !== normalization) return failure(503, 'report_normalization_changed');
    const chosen = subject_id === null ? saved.phrases : [subject_id];
    const quotes = chosen.length * saved.quotes;
    if (chosen.some(id => !saved.phrases.includes(id)) || row_offset > saved.phrases.length || evidence_offset > quotes) {
      return failure(422, 'analytics_findings_request_invalid');
    }
    const result = literalsResponse({ ...request, row_offset: 0, evidence_offset: 0, subject_id: null, category_id: null });
    const [row] = result.row_page.items;
    const [quote] = result.evidence_page.items;
    return Response.json({ ...result, subject_id, category_id, normalization_sha256: normalization,
      row_page: page(saved.phrases.length, row_offset, request.row_limit, index =>
        ({ ...row, subject_id: saved.phrases[index], literal_key: `item ${saved.phrases[index]}` })),
      evidence_page: page(quotes, evidence_offset, request.evidence_limit, index => {
        const start = index % saved.quotes;
        return { ...quote, subject_id: chosen[Math.floor(index / saved.quotes)],
          reference: { ...quote.reference, span: { start, end: start + 1 } } };
      }) });
  }
  return { saved, read: (request: LiteralsRequest, signal?: AbortSignal) =>
    createLiteralsClient({ fetcher: async () => answer(request) }).read(request, signal) };
}
