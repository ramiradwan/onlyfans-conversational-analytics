/** Story-only findings fixture using synthetic responses and source text. */
import { Box } from '@mui/material';
import { useEffect, useMemo, useRef, useState } from 'react';

import { findingsAccount, findingsBaselineFixture, findingsSource, topicStory } from './findingsFixtures';
import { literalsResponse } from './literalsFixtures';
import publishedComparison from '../../../shared/analytics/findings-comparison.v5.json';
import publishedEvidence from '../../../shared/analytics/findings-evidence.v5.json';
import publishedResponse from '../../../shared/analytics/findings-response.v5.json';
import { FindingsClientError } from '../analytics/findingsClient';
import { parseFindings, parseGroupedFindings } from '../analytics/findingsContract';
import { labels } from '../analytics/findingsCopy';
import { publication, type FindingsScope } from '../analytics/findingsPublication';
import { parseLiterals } from '../analytics/literalsContract';
import { parseSourceEvidence } from '../analytics/questionContract';
import { TaskFindings } from '../components/analytics/TaskFindings';
import { createFindingsStore } from '../store/findingsStore';
import { createLiteralsStore } from '../store/literalsStore';
import { createBridgeTransportStore } from '../store/transportStore';

export function FindingsFixture({ kind = 'synthetic', pending = false }: { kind?: 'synthetic' | 'published' | 'comparison'; pending?: boolean }) {
  const scenario = useRef(new URLSearchParams(location.search).get('state') ?? 'normal');
  const [revision, publish] = useState(1);
  useEffect(() => {
    const update = (event: Event) => {
      scenario.current = (event as CustomEvent<string>).detail;
      publish(n => n + 1);
    };
    window.addEventListener('findings:publish', update);
    return () => window.removeEventListener('findings:publish', update);
  }, []);
  const wire = kind === 'comparison' ? publishedComparison : publishedResponse;
  const baseline: FindingsScope = useMemo(() => kind === 'synthetic' ? {
    ...findingsBaselineFixture, publication_revision: revision,
    publication_id: revision.toString(16).padStart(8, '0') + findingsBaselineFixture.publication_id.slice(8),
    requested_window: { scope: 'requested', start: '2026-11-17T00:00:00.000Z', end: '2026-12-16T23:59:59.999Z' },
  } : {
    ...publication.parse(wire.publication),
    requested_window: { scope: 'requested', start: wire.requested_window.start, end: wire.requested_window.end },
  }, [kind, wire, revision]);
  const controller = useMemo(() => createFindingsStore({
    read: async (request) => {
      if (pending) throw new FindingsClientError('building', labels.waiting);
      if (scenario.current === 'failed') throw new FindingsClientError('error', labels.unavailable);
      // A failure that the app does not repeat by itself.
      if (scenario.current === 'refused') throw new FindingsClientError('error', labels.unavailable, false);
      if (scenario.current === 'loading') return new Promise(() => {});
      if (kind === 'synthetic') return parseGroupedFindings(await topicStory(request, scenario.current), request);
      return parseFindings(wire, { ...request, direction: 'all', evidence_limit: wire.evidence_page.limit });
    },
    context: async ({ reference }, source) => {
      if (!source.stored_version_kept) throw new Error('Surrounding messages are unavailable in this fixture.');
      const { text, direction, browser_span } = source;
      return { schema_version: 'analytics-evidence-context.v2', reference, checked_at: source.checked_at,
        anchor_index: 1, items: [
          { reference: { ...reference, message_ref: `m1:${'f'.repeat(64)}`, span: null,
            sent_at: new Date(Date.parse(reference.sent_at) - 60000).toISOString() },
            text: 'I can make it this afternoon.', direction: 'outbound', browser_span: null },
          { reference, text, direction, browser_span, stored_version_kept: true },
        ], reply_to: 0, has_earlier_stored_items: true, has_later_stored_items: false };
    },
    evidence: async (reference) => {
      if (kind !== 'synthetic') return parseSourceEvidence(publishedEvidence.resolved_evidence, reference);
      if (scenario.current !== 'stored-version-kept') return findingsSource(reference);
      return { ...findingsSource(reference), text: 'What time for yoga today?', browser_span: reference.span ?? null,
        stored_version_kept: true };
    },
  }, { view: kind === 'synthetic' ? 'grouped' : null }), [kind, pending, wire]);
  const literalsController = useMemo(() => createLiteralsStore({
    read: async (request) => {
      if (kind !== 'synthetic') throw new Error('Only recorded findings are available in this fixture.');
      return parseLiterals(literalsResponse(request), request);
    },
    context: async () => { throw new Error('Surrounding messages are unavailable in this fixture.'); },
    evidence: async (reference) => findingsSource(reference),
  }), [kind]);
  const transport = useMemo(() => {
    const state = { ...createBridgeTransportStore().getState(), creatorAccountId: kind === 'synthetic' ? findingsAccount : publishedEvidence.account_id,
      connection: 'connected' as const, readModelState: 'realtime' as const,
      projection: { status: 'current' as const, canonical_revision: baseline.source_revision, projected_revision: baseline.source_revision, projected_at: '2026-09-19T12:00:00Z', reason: null } };
    return { getState: () => state, subscribe: () => () => undefined };
  }, [baseline.source_revision, kind]);
  return <Box sx={{ p: '16px', maxWidth: '72rem', mx: 'auto' }}>
    <TaskFindings baseline={baseline} controller={controller} literalsController={literalsController} transport={transport} />
  </Box>;
}
