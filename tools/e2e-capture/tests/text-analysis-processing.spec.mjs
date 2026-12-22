import { performance } from 'node:perf_hooks';
import { expect, test } from '@playwright/test';

import { assertJournalOrder, check, dropNextReply, fixture, prepareProfile, processingCommand, readJson, ready, sameMeaning,
  stats, withTextAnalysis, observeSavedRead } from '../lib/text-analysis-browser.mjs';

test('first saved finding is visible after explicit processing enablement', async ({}, testInfo) => {
  await withTextAnalysis('joint', async (x) => {
    await prepareProfile(x);
    await expect(x.page.getByRole('combobox', { name: 'Analysis', exact: true })).toHaveCount(0);
    const before = await stats(x.page);
    check(before.canonical.sealed_results === 0 && before.engine.analyze_count === 0, 'no_early_processing');
    const started = performance.now();
    let confirmed = null;
    await processingCommand(x.page, 'enable', { beforeConfirm: () => { confirmed = performance.now(); } });
    const acknowledged = performance.now();

    // Do not wait for all jobs, request a refresh, or insert new source data.
    const navigationStarted = performance.now();
    const reads = new Set();
    x.page.on('request', request => {
      if (request.method() === 'GET') reads.add(new URL(request.url()).pathname);
    });
    let releaseAccess;
    const pendingAccess = new Promise(resolve => { releaseAccess = resolve; });
    await x.page.route('**/api/v1/nlp/paid-insights', async route => {
      await pendingAccess;
      await route.continue();
    }, { times: 1 });
    try {
      await ready(x.page, x.log, '/analytics', x.conversationCount);
      await expect(x.page.locator('[role=tab]').filter({ hasText: 'Recurring mentions' })).toBeDisabled();
      await expect(x.page.getByRole('region', { name: 'Text analysis previews' })).toHaveCount(0);
    } finally { releaseAccess(); }
    const results = x.page.locator('[data-journey-state="findings.results"]');
    const firstFinding = results.getByRole('button', { name: /topic[.]synthetic/ });
    await expect(firstFinding).toBeVisible();
    await expect(firstFinding).toHaveAccessibleName(/(?:<1|[1-9][0-9]*)% of messages/);
    const visible = performance.now();

    const after = await stats(x.page);
    check(!reads.has('/api/v1/insights/events'), 'no_parallel_publication_stream');
    check(!reads.has('/api/v1/nlp/dependencies'), 'no_model_poll');
    check(!reads.has('/api/v1/nlp/recurring-views/progress'), 'no_progress_poll');
    check(after.canonical.sealed_results > 0 && after.source_count === before.source_count
      && after.canonical.preview_spent === 0, 'first_saved_finding');
    check(x.log.projections.every(item => item.canonical_revision === 1), 'unchanged_conversation_data');
    const execution = x.log.requests.filter(item => item.path === '/api/v1/nlp/execution');
    check(execution.length === 1 && execution[0].body.action === 'enable', 'single_enable');
    check(confirmed !== null && started <= confirmed && confirmed <= acknowledged
      && acknowledged <= navigationStarted && navigationStarted <= visible, 'timing_order');

    // One monotonic test-driver clock across navigation. No identifiers, messages,
    // raw requests, model labels or absolute timestamps are included in the attachment.
    await testInfo.attach('first-saved-finding-timing', { contentType: 'application/json',
      body: JSON.stringify({ schema: 'first-saved-finding-timing.v1',
        scope: 'synthetic-source-browser',
        initial_data: 'already_saved',
        review_to_confirmation_ms: Math.round(confirmed - started),
        confirmation_to_acknowledgment_ms: Math.round(acknowledged - confirmed),
        navigation_to_visible_finding_ms: Math.round(visible - navigationStarted),
        confirmation_to_visible_finding_ms: Math.round(visible - confirmed),
      }) });
  });
});

test('processing commands preserve durable enrollment and canonical findings', async () => {
  await withTextAnalysis('joint', async (x) => {
    const navigate = (route = '/settings') => ready(x.page, x.log, route, x.conversationCount);
    const before = await stats(x.page);
    check(before.canonical.sealed_results === 0 && before.canonical.client_intents === 0, 'passive_processing');
    await prepareProfile(x);
    await expect(x.page.getByRole('combobox', { name: 'Analysis', exact: true })).toHaveCount(0);
    const lostEnable = await dropNextReply(x.page, '/api/v1/nlp/execution');
    await processingCommand(x.page, 'enable', { unknown: true });
    const forwarded = await lostEnable.received; await lostEnable.close();
    check(forwarded.value.receipt.command_key === forwarded.body.command_key && forwarded.value.current.state === 'enabled', 'lost_enable_identity');
    const processing = x.page.getByRole('region', { name: 'Account text processing', exact: true });
    await expect(processing.getByRole('button', { name: 'Pause processing', exact: true })).toBeEnabled();
    await expect(processing.getByText('Enabled', { exact: true })).toBeVisible();
    check(x.log.requests.filter(item => item.path === '/api/v1/nlp/execution').length === 1, 'one_enable_after_loss');
    await expect(x.page.getByText('Enabled', { exact: true })).toBeVisible();
    await expect.poll(async () => (await stats(x.page)).canonical.sealed_results,
      { message: 'The licensed worker must seal every frozen source.' }).toBe(fixture.messages.length);
    const computed = await stats(x.page);
    check(computed.engine.analyze_count > 0 && computed.canonical.result_members === fixture.messages.length && computed.canonical.preview_spent === 0
      && computed.canonical.preview_outputs === 0, 'processing_result');
    const original = x.log.requests.find((item) => item.path === '/api/v1/nlp/execution');
    const firstReceipt = await readJson(x.page, `/api/v1/nlp/execution/commands/${original.body.command_key}`);
    check(firstReceipt.status === 200 && firstReceipt.value.receipt.command_key === original.body.command_key
      && sameMeaning(firstReceipt.value.receipt, forwarded.value.receipt) && sameMeaning(original.body, forwarded.body), 'processing_receipt_missing');
    await navigate('/analytics');
    const results = x.page.locator('[data-journey-state="findings.results"]');
    await expect(results).toBeVisible();
    const both = x.page.getByRole('radio', { name: 'Both', exact: true });
    const topic = results.getByRole('button', { name: /topic[.]synthetic/ });
    const dialogRows = x.page.getByRole('dialog', { name: 'All mentions' });
    const showMentions = async () => {
      await results.getByRole('button', { name: 'See all topics' }).click();
      await x.page.getByRole('radio', { name: 'Mentions' }).click();
    };
    const mention = dialogRows.getByRole('button', { name: /concept[.]synthetic/ });
    await both.click();
    await topic.click();
    const counts = x.conversationCount === 1 ? ', all in one conversation.' : ' in ' + x.conversationCount + ' conversations.';
    await expect(results.getByText('2 messages' + counts, { exact: false })).toBeVisible();
    await showMentions();
    await expect(dialogRows.getByText('concept.secondary', { exact: true })).toBeVisible();
    await mention.click();
    await expect(results.getByText(/4 mentions in 2 messages/)).toBeVisible();
    await results.getByRole('button', { name: 'See all topics' }).click();
    await expect(x.page.getByRole('dialog', { name: 'All topics' }).getByText('topic.secondary', { exact: true })).toBeVisible();
    await x.page.keyboard.press('Escape');
    await navigate();
    await processingCommand(x.page, 'pause');
    const paused = await stats(x.page);
    await navigate('/analytics');
    const { value: snapshot } = await observeSavedRead(x.page, '/api/v1/insights/findings', () => both.click(),
      request => new URL(request.url()).searchParams.get('direction') === 'all');
    check(snapshot.processing_mode === 'paused', 'paused_findings_read');
    await expect(results).toBeVisible();
    const pausedLine = results.locator('[data-visual="counting-line"]');
    if (snapshot.tasks.find(item => item.task === 'message_topics').availability === 'pending') {
      await expect(pausedLine).toContainText('Reading was paused.');
    } else await expect(pausedLine).not.toContainText('Reading was paused.');
    check((await stats(x.page)).engine.analyze_count === paused.engine.analyze_count, 'paused_reanalysis');
    const unchanged = async () => {
      const current = await stats(x.page);
      check(current.engine.analyze_count === paused.engine.analyze_count
        && current.canonical.sealed_results === paused.canonical.sealed_results
        && current.canonical.result_members === paused.canonical.result_members, 'saved_read_reanalysis');
    };
    const readFromUi = async (pathname, action, accept = () => true) => {
      const result = await observeSavedRead(x.page, pathname, action, accept);
      await unchanged();
      return result;
    };
    const findings = '/api/v1/insights/findings';
    const selectCategory = async (task, category, button) => {
      const { value } = await readFromUi(findings, () => button.click(),
        (request) => new URL(request.url()).searchParams.get('category_id') === category);
      check(value.processing_mode === 'paused' && value.evidence_page.total === (task === 'message_topics' ? 2 : 4)
        && value.evidence_page.items.every((item) => item.task === task && item.category_id === category)
        && new Set(value.evidence_page.items.map((item) => item.reference.conversation_ref)).size === 1, 'category_source_selection');
      value.evidence_page.items.sort((a, b) => Date.parse(b.reference.sent_at) - Date.parse(a.reference.sent_at));
      return value;
    };
    const openSource = async (item, button, baseline) => {
      const { value: source, body } = await readFromUi('/api/v1/insights/questions/evidence', () => button.click());
      check(sameMeaning(body, item.reference) && sameMeaning(source.reference, item.reference), 'source_reference');
      const message = fixture.messages.find((entry) => entry.message_id === source.location.message_id);
      check(Boolean(message) && source.location.conversation_id === fixture.messages[0].conversation_id
        && source.text === message.text && source.direction === message.direction, 'source_identity');
      const dialog = x.page.getByRole('dialog', { name: 'Saved message', exact: true });
      await expect(dialog.locator('blockquote')).toHaveText(message.text);
      if (item.reference.span) {
        const points = Array.from(message.text), { start, end } = item.reference.span;
        check(start === 7 && end === 11, 'second_occurrence');
        await expect(dialog.locator('mark')).toHaveText(points.slice(start, end).join(''));
        const surrounding = await dialog.locator('mark').evaluate((mark) => ({ before: mark.previousSibling?.textContent ?? '', after: mark.nextSibling?.textContent ?? '' }));
        check(surrounding.before === points.slice(0, start).join('') && surrounding.after === points.slice(end).join(''), 'exact_unicode_highlight');
        check(source.browser_span.start === points.slice(0, start).join('').length
          && source.browser_span.end === points.slice(0, end).join('').length, 'browser_offsets');
      } else {
        check(source.browser_span === null, 'topic_whole_message');
        await expect(dialog.locator('mark')).toHaveCount(0);
      }
      const { value: context, body: request } = await readFromUi('/api/v1/insights/questions/evidence/context',
        () => dialog.getByRole('button', { name: 'Show surrounding messages', exact: true }).click());
      check(sameMeaning(request, { reference: item.reference, request_version: 'analytics-findings-request.v1',
        expected_publication_id: baseline.publication.publication_id, before: 5, after: 5, include_reply: true })
        && context.schema_version === 'analytics-evidence-context.v2'
        && sameMeaning(context.reference, source.reference) && context.items.length === 2
        && context.items.every(entry => entry.reference.report_publication === baseline.publication.publication_id)
        && !context.has_earlier_stored_items && !context.has_later_stored_items, 'context_binding');
      const anchor = context.items[context.anchor_index];
      check(sameMeaning(anchor.reference, source.reference) && anchor.text === source.text
        && sameMeaning(anchor.browser_span, source.browser_span)
        && context.items.every((entry) => entry.reference.account_ref === source.reference.account_ref
          && entry.reference.conversation_ref === source.reference.conversation_ref)
        && sameMeaning(context.items.map((entry) => entry.text), [...fixture.messages].reverse().map((entry) => entry.text))
        && context.items.every((entry, index) => index === context.anchor_index || entry.browser_span === null && entry.reference.span == null)
        && context.items[0].reference.message_ref !== context.items[1].reference.message_ref, 'context_inventory');
      const contextView = dialog.getByLabel('Surrounding saved messages', { exact: true });
      await expect(contextView).toBeVisible();
      for (const entry of fixture.messages) await expect(contextView.getByText(entry.text, { exact: true })).toBeVisible();
      await expect(contextView.getByText(/^This quote · /)).toHaveCount(1);
      await expect(contextView.locator('mark')).toHaveCount(item.reference.span ? 1 : 0);
      await dialog.getByRole('button', { name: 'Close', exact: true }).click(); await expect(dialog).toHaveCount(0);
      await unchanged();
    };
    const entries = results.getByRole('button', { name: /^Open the message from/ });
    const topicSources = await selectCategory('message_topics', 'topic.synthetic', topic);
    await openSource(topicSources.evidence_page.items[0], entries.first(), topicSources);
    await showMentions();
    const mentionSources = await selectCategory('concept_mentions', 'concept.synthetic', mention);
    const occurrence = mentionSources.evidence_page.items.findIndex((item) => item.reference.span?.start === 7);
    check(occurrence >= 0, 'second_occurrence_missing');
    await openSource(mentionSources.evidence_page.items[occurrence], entries.nth(occurrence), mentionSources);
    const literals = '/api/v1/insights/findings/literals';
    const { value: values } = await readFromUi(literals, () => x.page.getByRole('button', { name: 'Show phrases', exact: true }).click());
    expect(values).toMatchObject({ availability: 'available', unavailable_reason: null });
    expect(values.row_page.items).toContainEqual(expect.objectContaining({ literal_key: 'café', occurrences: 4,
      supporting_messages: 2, supporting_conversations: x.conversationCount }));
    const literal = values.row_page.items.find((item) => item.literal_key === 'café');
    const { value: literalSources } = await readFromUi(literals, () => x.page.getByRole('button', { name: 'Show quotes for café · Row ' + (values.row_page.items.indexOf(literal) + 1), exact: true }).click(),
      (request) => { const params = new URL(request.url()).searchParams;
        return params.get('subject_id') === String(literal.subject_id) && params.get('category_id') === literal.category_id; });
    check(literalSources.subject_id === literal.subject_id && literalSources.category_id === literal.category_id
      && literalSources.evidence_page.total === 4
      && sameMeaning(literalSources.category_filter, { task: 'concept_mentions', category_id: 'concept.synthetic' }), 'literal_selection');
    const literalOccurrence = literalSources.evidence_page.items.findIndex((item) => sameMeaning(item.reference, mentionSources.evidence_page.items[occurrence].reference));
    check(literalOccurrence >= 0, 'literal_source_identity');
    await openSource(literalSources.evidence_page.items[literalOccurrence], x.page.getByRole('button', { name: new RegExp(`^Quote ${literalOccurrence + 1}:`) }), literalSources);
    await navigate();
    await processingCommand(x.page, 'resume');
    await processingCommand(x.page, 'retire');
    const recovery = x.page.locator('[data-journey-state="textanalysis.processing_recovery"]');
    await expect(recovery).toHaveCount(0);
    check((await stats(x.page)).canonical.client_intents === 4, 'four_processing_changes');
    const current = x.page.getByRole('region', { name: 'Account text processing', exact: true });
    await expect(current.getByText('Off', { exact: true })).toBeVisible();
    const retainedReceipt = await readJson(x.page, `/api/v1/nlp/execution/commands/${original.body.command_key}`);
    check(retainedReceipt.status === 200 && sameMeaning(retainedReceipt.value.receipt, firstReceipt.value.receipt)
      && retainedReceipt.value.current.state === 'retired' && retainedReceipt.value.current.enrollment_id === null
      && retainedReceipt.value.current.mode_version === firstReceipt.value.receipt.mode_version + 3
      && retainedReceipt.value.current.capsule_available === false, 'processing_receipt_rebound');
    await x.log.settle(); assertJournalOrder(x.log);
    const commands = x.log.requests.filter((item) => item.path === '/api/v1/nlp/execution');
    check(commands.map((item) => item.body.action).join(',') === 'enable,pause,resume,retire'
      && new Set(commands.map((item) => item.body.command_key)).size === 4, 'processing_commands');
    const retired = await readJson(x.page, `/api/v1/nlp/execution/commands/${commands.at(-1).body.command_key}`);
    check(retired.status === 200 && retired.value.receipt.state === 'retired' && retired.value.receipt.enrollment_id === null
      && retired.value.receipt.mode_version === retainedReceipt.value.current.mode_version
      && sameMeaning(retired.value.current, retainedReceipt.value.current), 'retirement_receipt');
    const final = await stats(x.page);
    check(final.canonical.sealed_results === computed.canonical.sealed_results && final.canonical.result_members === computed.canonical.result_members
      && final.engine.analyze_count === paused.engine.analyze_count && final.canonical.client_intents === 4, 'processing_retention');
    check(!x.log.requests.some((item) => item.path.startsWith('/api/v1/nlp/previews')
      || item.path === '/api/v1/nlp/dependencies' && item.body.action !== 'prepare'), 'processing_side_effect');
  }, { sharedConversation: true });
});
