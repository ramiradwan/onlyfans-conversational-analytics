import { describe, expect, it } from 'vitest';
import { parseEvidenceContext } from '../src/analytics/questionContract';
import { findingsSource, findingsResponse } from '../src/story-only/findingsFixtures';
const reference = findingsResponse().evidence_page.items[0].reference;
const response = () => findingsSource(reference);
const source = response().items[0];
describe('saved evidence context contract', () => {
  it('applies the same source ID limits to both sides of the chat link', () => {
    for (const id of ['a'.repeat(257), '😀'.repeat(512)]) {
      const location = { conversation_id: id, message_id: id };
      expect(parseEvidenceContext({ ...response(), location }, reference).location).toEqual(location);
    }
    for (const id of ['a'.repeat(513), '😀'.repeat(513), '\uD800', ' ', 'a\u0085']) {
      const location = { conversation_id: id, message_id: id };
      expect(() => parseEvidenceContext({ ...response(), location }, reference)).toThrow();
    }
  });
  it('accepts the stored version notice and rejects non-boolean notices', () => {
    const page = response();
    const marked = { ...page, items: [{ ...page.items[0], stored_version_kept: true }] };
    expect(parseEvidenceContext(marked, reference).items[0].stored_version_kept).toBe(true);
    expect(() => parseEvidenceContext({ ...page, items: [{ ...page.items[0], stored_version_kept: 'yes' }] },
      reference)).toThrow();
  });
  it('accepts only requested, same-conversation, distinct, unquoted originals', () => {
    const target = { ...response().items[0], browser_span: null, reference: { ...reference, span: null,
      message_ref: `m1:${'0'.repeat(64)}`, sent_at: '2021-01-01T00:00:00Z' } };
    const linked = { ...response(), reply_to: target };
    expect(parseEvidenceContext(linked, reference).reply_to).toEqual(target);
    expect(() => parseEvidenceContext(linked, reference, false)).toThrow();
    const nearby = { ...linked, reply_to: 0, anchor_index: 1, items: [target, ...linked.items] };
    expect(parseEvidenceContext(nearby, reference).reply_to).toBe(0);
    for (const reply_to of [target, 1, 2, false, { ...target, reference: { ...target.reference,
      message_ref: `m1:${'3'.repeat(64)}`, conversation_ref: `c1:${'a'.repeat(64)}` } }]) {
      expect(() => parseEvidenceContext({ ...nearby, reply_to }, reference)).toThrow();
    }
  });
  it('accepts equal-time stored neighbors without ordering opaque references and rejects invalid neighbors', () => {
    const neighbor = { reference: { ...reference, message_ref: `m1:${'0'.repeat(64)}`, span: null }, text: 'A saved reply', direction: source.direction, browser_span: null };
    const value = { ...response(), anchor_index: 1, items: [neighbor, response().items[0], { ...neighbor, reference: { ...neighbor.reference, message_ref: `m1:${'f'.repeat(64)}` } }] };
    expect(parseEvidenceContext(value, reference).items).toHaveLength(3);
    for (const field of ['account_ref', 'conversation_ref', 'source_revision'] as const) {
      const invalid = structuredClone(value);
      Object.assign(invalid.items[0].reference, { [field]: field === 'source_revision' ? reference.source_revision + 1 : `${field === 'account_ref' ? 'a1' : 'c1'}:${'9'.repeat(64)}` });
      expect(() => parseEvidenceContext(invalid, reference)).toThrow();
    }
    expect(() => parseEvidenceContext(value, reference, false)).toThrow();
    expect(() => parseEvidenceContext({ ...value, extra: true }, reference)).toThrow();
    expect(() => parseEvidenceContext({ ...value, projection_digest: `sha256:${'9'.repeat(64)}` }, reference)).toThrow();
    const reversed = structuredClone(value); reversed.items[0].reference.sent_at = '2099-01-01T00:00:00Z';
    expect(() => parseEvidenceContext(reversed, reference)).toThrow();
    const spanned = structuredClone(value); spanned.items[0].reference.span = { start: 0, end: 1 };
    expect(() => parseEvidenceContext(spanned, reference)).toThrow();
  });
  it('verifies Unicode codepoint spans as UTF-16 offsets', () => {
    const unicodeRef = { ...reference, span: { start: 1, end: 2 } };
    const unicodeSource = { ...source, reference: unicodeRef, text: 'A\u{1f600}B', browser_span: { start: 1, end: 3 } };
    const value = { ...response(), reference: unicodeRef, items: [{ reference: unicodeRef,
      text: unicodeSource.text, direction: unicodeSource.direction, browser_span: unicodeSource.browser_span }] };
    expect(parseEvidenceContext(value, unicodeRef).items[0].browser_span?.end).toBe(3);
    value.items[0].browser_span.end = 2;
    expect(() => parseEvidenceContext(value, unicodeRef)).toThrow();
  });

  it('binds the exact verified anchor and rejects changed version, generation, bounds, duplicates and native locations', () => {
    expect(parseEvidenceContext(response(), reference).items).toHaveLength(1);
    const mutations = [
      (v: ReturnType<typeof response>) => { v.items[0].reference = { ...reference, source_version_digest: 'sha256:' + '9'.repeat(64) }; },
      (v: ReturnType<typeof response>) => { v.anchor_index = 1; },
      (v: ReturnType<typeof response>) => { v.reference = { ...v.reference, report_publication: '1123456789ab4def8123456789abcdef' }; },
      (v: ReturnType<typeof response>) => { v.items.push(v.items[0]); },
      (v: ReturnType<typeof response>) => { Object.assign(v.items[0], { location: v.location }); },
      (v: ReturnType<typeof response>) => { v.items[0].browser_span = { start: 999, end: 1000 }; },
    ];
    for (const mutate of mutations) { const value = structuredClone(response()); mutate(value);
      expect(() => parseEvidenceContext(value, reference)).toThrow(); }
    expect(() => parseEvidenceContext({ ...response(), conversation_title: null }, reference)).toThrow();
  });
});
