import { describe, expect, it } from 'vitest';

import { AnalyticsContractError, parseAnalyticsUpdate } from '../src/analytics';
import { analyticsUpdateFixture, DIGEST } from './analyticsFixture';

describe('strict analytics contract', () => {
  it('parses a valid analytics update document', () => {
    const update = analyticsUpdateFixture();
    expect(parseAnalyticsUpdate(update).source_revision).toBe(42);
    for (const field of ['message_enrichments', 'conversation_metrics', 'priorityScores', 'unreadCounts']) {
      expect(() => parseAnalyticsUpdate({ ...update, [field]: [] })).toThrow(AnalyticsContractError);
    }
    expect(() => parseAnalyticsUpdate({ ...update, all_conversations_model: 'false' })).toThrow(AnalyticsContractError);
  });

  it.each([
    ['conversation calibration', (value: any) => { delete value.all_conversations_model; }],
    ['source revision', (value: any) => { delete value.source_revision; }],
    ['requested window', (value: any) => { delete value.requested_window; }],
    ['slice provenance', (value: any) => { delete value.slice_provenance.topics; }],
    ['metric provenance', (value: any) => { delete value.metric_provenance.creator_metrics; }],
    ['sentiment provenance', (value: any) => { delete value.sentiment_trend.provenance; }],
  ])('rejects missing %s', (_label, mutate) => {
    const value: any = analyticsUpdateFixture();
    mutate(value);
    expect(() => parseAnalyticsUpdate(value)).toThrow(AnalyticsContractError);
  });

  it.each(['creator_account_id', 'conversation_id', 'participant_id', 'message_id', 'displayName', 'content']) (
    'rejects forbidden raw property %s anywhere in analytics',
    (key) => {
      const value: any = analyticsUpdateFixture();
      value.creator_metrics[key] = 'secret';
      expect(() => parseAnalyticsUpdate(value)).toThrow(/Forbidden analytics property/);
    },
  );

  it('reads an answer without the values over all messages and nothing else incomplete', () => {
    const partial: any = analyticsUpdateFixture();
    partial.creator_metrics = partial.graph = null;
    partial.analyzer_provenance = [];
    for (const name of ['conversation_metrics', 'creator_metrics', 'graph']) {
      delete partial.slice_windows[name];
      delete partial.slice_provenance[name];
      delete partial.metric_provenance[name];
    }
    expect(parseAnalyticsUpdate(partial).creator_metrics).toBeNull();
    delete partial.slice_provenance.topics;
    expect(() => parseAnalyticsUpdate(partial)).toThrow(/topics has incomplete window provenance/);
  });

  it('rejects parts from different states of the count and unknown contract fields', () => {
    const mixed: any = analyticsUpdateFixture();
    mixed.sentiment_trend.source_revision += 1;
    expect(() => parseAnalyticsUpdate(mixed)).toThrow(/does not match the answer it came with/);

    const unknown: any = analyticsUpdateFixture();
    unknown.not_in_contract = DIGEST;
    expect(() => parseAnalyticsUpdate(unknown)).toThrow(AnalyticsContractError);
  });
});
