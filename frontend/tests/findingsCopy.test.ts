import { describe, expect, it, vi } from 'vitest';

import { compareNote, countLines, countingLine, dateLine, groupSentence, headline, messagesSentence, notFound, notFoundTitle,
  percentLabel, rankRows, rowShare, rowTag, rowTrend, shownTask } from '../src/analytics/findingsCopy';
import { findingsScope } from '../src/analytics/findingsPublication';
import { formatDateLabel } from '../src/analytics/formatAnalytics';
import { findingsRequest, findingsResponse, topicStory } from '../src/story-only/findingsFixtures';

function sample() {
  const result = findingsResponse();
  result.direction = 'inbound';
  result.processing_mode = 'enabled';
  const task = result.tasks[0];
  const row = task.rows[0];
  const previous = result.comparison.tasks[0];
  return { result, task, row, previous };
}

describe('Topics honesty', () => {
  it('01 distinguishes unfinished and incomplete reads from complete reads', () => {
    const { result, task } = sample();
    expect(countingLine(result, task)).toEqual({
      icon: 'clock', text: 'Based on 2 of 7 messages from fans.', status: 'Reading was enabled. To pause it, go to Settings.',
    });
    task.availability = 'partial';
    expect(countingLine(result, task)).toEqual({ icon: 'info', text: 'Based on 2 of 7 messages from fans.' });
    task.complete_messages = 0;
    expect(countingLine(result, task)?.text).toBe('None of the 7 messages from fans could be read in full.');
    task.availability = 'pending';
    expect(countingLine(result, task)?.text).toBe('1 message from fans is waiting to be read.');
    task.pending_messages = 0;
    task.scan_complete = false;
    expect(countingLine(result, task)?.text).toBe('Messages are still being found.');
  });

  it('02 omits the total before discovery ends', () => {
    const { result, task } = sample();
    task.scan_complete = false;
    expect(countingLine(result, task)?.text).toBe('Based on the 2 messages from fans read so far.');
    expect(countLines(task)[0].label).toBe('Messages found so far');
  });

  it('03 qualifies every pending leader and no finished leader', () => {
    const { result, task, row } = sample();
    for (const state of ['current', 'partial', 'pending'] as const) {
      task.availability = state;
      for (const label of ['resolved', 'id_only'] as const) {
        row.label_status = label;
        expect(/so far/i.test(headline(result, task))).toBe(state === 'pending');
        expect(/so far/i.test(headline(result, result.tasks[1]))).toBe(true);
      }
    }
  });

  it.each([
    ['inbound', 'No results from fans for these dates'],
    ['outbound', 'No results from you for these dates'],
    ['all', 'No results for these dates'],
  ] as const)('describes an empty result for %s', (direction, expected) => {
    const { result, task } = sample();
    result.direction = direction;
    task.eligible_messages = 0;
    task.scan_complete = true;
    expect(headline(result, task)).toBe(expected);
  });

  it('04 names only a clear short resolved leader and respects direction', () => {
    const { result, task, row } = sample();
    task.availability = 'current';
    expect(headline(result, task)).toBe('Fans talk most about Example topic');
    result.direction = 'outbound';
    expect(headline(result, task)).toBe('You talk most about Example topic');
    result.direction = 'all';
    expect(headline(result, task)).toBe('The most common topic is Example topic');
    const plain = 'What you and your fans talk about';
    task.rows.push({ ...row, category_id: 'second', display_label: 'Second' });
    expect(headline(result, task)).toBe(plain);
    task.rows.pop();
    row.label_status = 'id_only';
    expect(headline(result, task)).toBe(plain);
    row.label_status = 'resolved';
    row.display_label = '🌸'.repeat(40);
    expect(headline(result, task)).toContain(row.display_label);
    row.display_label += 'x';
    expect(headline(result, task)).toBe(plain);
    row.complete_supporting_messages = 0;
    expect(shownTask(result)).toBe(result.tasks[1]);
  });

  it('05 uses the served share without normalizing or rounding a positive share to zero', () => {
    const { row } = sample();
    row.share_of_complete_messages = 0.003;
    expect(rowShare(row)).toBe(0.003);
    expect(percentLabel(rowShare(row)!)).toBe('<1%');
    expect(percentLabel(0.244)).toBe('24%');
    row.complete_supporting_messages = 0;
    row.share_of_complete_messages = 0;
    expect(rowShare(row)).toBeNull();
    expect(rowTag(row)).toBe('partly-read-only');
  });

  it('06 puts only named zeros under the right not-found heading', () => {
    const { task, row } = sample();
    const absent = { ...row, supporting_messages: 0, complete_supporting_messages: 0, category_id: 'other' };
    task.rows.push(absent, { ...absent, label_status: 'id_only', category_id: 'third' });
    expect(rankRows(task)).toEqual([row]);
    expect(notFound(task)).toEqual([absent]);
    expect(notFoundTitle(task)).toBe('Not found so far');
    task.availability = 'partial';
    expect(notFoundTitle(task)).toBe('Not found in the messages read');
    task.availability = 'current';
    expect(notFoundTitle(task)).toBe('Didn’t come up');
  });

  it('07 compares only finished periods with a denominator and distinguishes ties', () => {
    const { result, task, row, previous } = sample();
    task.availability = 'current';
    const trend = () => rowTrend(result, task, row);
    expect(trend()).toBeNull();
    previous.complete_messages = 100;
    const prior = previous.rows[0];
    prior.share_of_complete_messages = 0.501;
    expect(trend()).toMatchObject({ direction: 'same', spoken: 'about the same as before' });
    prior.share_of_complete_messages = 0.18;
    expect(trend()).toMatchObject({ direction: 'up', spoken: 'up from 18%' });
    prior.share_of_complete_messages = 0.8;
    expect(trend()?.direction).toBe('down');
    prior.share_of_complete_messages = 0;
    prior.supporting_messages = 1;
    expect(trend()).toBeNull();
    prior.share_of_complete_messages = 0.18;
    task.availability = 'pending';
    expect(trend()).toBeNull();
    task.availability = 'partial';
    previous.availability = 'pending';
    expect(trend()).toBeNull();
    previous.availability = 'current';
    result.comparison.availability = 'unavailable';
    expect(trend()).toBeNull();
    for (const [reason, text] of [
      ['unbounded_window', 'To see what is rising, choose a start and an end date.'],
      ['zero_width_window', 'To see what is rising, choose a longer date range.'],
      ['window_out_of_range', 'These dates start too early to compare with the time before.'],
    ] as const) {
      result.comparison.unavailable_reason = reason;
      expect(compareNote(result, task)).toBe(text);
    }
  });

  it('F2-5 rounds 29 of 200 up for rows, groups and trends in both directions', () => {
    const { result, task, row, previous } = sample();
    task.availability = 'current';
    task.complete_messages = previous.complete_messages = 200;
    row.share_of_complete_messages = 29 / 200;
    previous.rows[0].share_of_complete_messages = 28 / 200;
    expect(percentLabel(row.share_of_complete_messages)).toBe('15%');
    expect(groupSentence(task, row)).toBe('15% of messages are about at least one of these.');
    expect(rowTrend(result, task, row)).toMatchObject({ direction: 'up', spoken: 'up from 14%' });
    previous.rows[0].share_of_complete_messages = 29 / 200;
    row.share_of_complete_messages = 0.14499999999999996;
    expect(percentLabel(row.share_of_complete_messages)).toBe('14%');
    expect(rowTrend(result, task, row)).toMatchObject({ direction: 'down', spoken: 'down from 15%' });
    for (let n = 0; n < 100; n++) expect(percentLabel((2 * n + 1) / 200)).toBe((n + 1) + '%');
  });

  it('F2-6 only claims absence for a complete prior period with no matches', () => {
    const { result, task, row, previous } = sample();
    task.availability = 'current';
    previous.availability = 'partial';
    previous.eligible_messages = 201;
    previous.complete_messages = 200;
    previous.failed_messages = 1;
    previous.rows[0].share_of_complete_messages = 0;
    expect(rowTrend(result, task, row)).toBeNull();
    previous.rows[0].share_of_complete_messages = 0.2;
    expect(rowTrend(result, task, row)?.spoken).toBe('up from 20%');
    previous.availability = 'current';
    previous.eligible_messages = 200;
    previous.failed_messages = 0;
    previous.rows[0].share_of_complete_messages = 0;
    expect(rowTrend(result, task, row)?.sentence).toMatch(/^It didn’t come up/);
  });

  it('F2-7 excludes the selected UTC day and preserves a last included fraction of a day', () => {
    const { result, task, previous } = sample();
    task.availability = 'current';
    previous.complete_messages = 1;
    const range = result.comparison.requested_window!;
    range.start = '2026-09-18T00:00:00.001Z';
    range.end = '2026-09-19T00:00:00Z';
    const day = (date: string) => formatDateLabel('2026-09-' + date + 'T00:00:00Z', 'UTC');
    expect(compareNote(result, task)).toBe('Arrows compare with ' + day('18') + ', the same length of time just before.');
    range.start = '2026-09-16T23:59:59Z';
    previous.complete_messages = 0;
    expect(compareNote(result, task)).toContain(day('16') + ' – ' + day('18'));
    range.end = '2026-09-19T00:00:00.000001Z';
    expect(compareNote(result, task)).toContain(day('16') + ' – ' + day('19'));
  });

  it.each(['America/Los_Angeles', 'Asia/Tokyo'])('keeps both Topics periods on UTC dates in %s', async zone => {
    vi.stubEnv('TZ', zone);
    try {
      expect(new Intl.DateTimeFormat().resolvedOptions().timeZone).toBe(zone);
      const baseline = findingsScope(findingsRequest.baseline, { startDate: '2026-09-19', endDate: '2026-09-20' });
      const result = await topicStory({ ...findingsRequest, baseline, direction: 'inbound' }, 'normal');
      const day = (date: string) => formatDateLabel('2026-09-' + date + 'T12:00:00Z', 'UTC');
      expect(dateLine(result)).toBe('Messages from fans, ' + day('19') + ' – ' + day('20') + '.');
      expect(compareNote(result, result.tasks[0])).toContain(day('17') + ' – ' + day('18'));
    } finally {
      vi.unstubAllEnvs();
    }
  });

  it('08 identifies one conversation without implying a number of fans', () => {
    const { task, row } = sample();
    expect(rowTag(row)).toBeNull();
    row.supporting_messages = 116;
    expect(rowTag(row)).toBe('one-conversation');
    expect(messagesSentence(task, row)).toBe('116 messages, all in one conversation.');
    row.supporting_conversations = 2;
    expect(rowTag(row)).toBeNull();
  });

  it('09 states a pause only in the past and only with reading outstanding', () => {
    const { result, task } = sample();
    for (const state of ['current', 'partial', 'pending'] as const) {
      for (const mode of ['paused', 'enabled'] as const) {
        task.availability = state;
        result.processing_mode = mode;
        const { text, status } = countingLine(result, task)!;
        const line = [text, status].join(' ');
        expect(line.includes('Reading was paused.')).toBe(mode === 'paused' && state === 'pending');
        expect(line).not.toMatch(/is paused|reading now|Resume processing/i);
      }
    }
    result.processing_mode = 'paused';
    task.complete_messages = task.eligible_messages = task.pending_messages = 0;
    task.scan_complete = false;
    expect(countingLine(result, task)?.text).toBe('Reading was paused. To continue, go to Settings.');
  });

  it('10 reconciles each breakdown and keeps the first two counts even at zero', () => {
    const { result } = sample();
    for (const task of [...result.tasks, ...result.comparison.tasks]) {
      const [total, ...parts] = countLines(task);
      expect(total.count).toBe(task.eligible_messages);
      expect(parts[0]).toEqual({ label: 'Read in full', count: task.complete_messages });
      expect(parts.slice(1).every(p => p.count > 0)).toBe(true);
      expect(parts.reduce((sum, p) => sum + p.count, 0)).toBe(total.count);
    }
  });

  it('11 takes group support from the group itself or omits it', () => {
    const { task } = sample();
    expect(groupSentence(task, { share_of_complete_messages: 0.42 })).toBe('42% of messages are about at least one of these.');
    expect(groupSentence(task, { share_of_complete_messages: null })).toBeNull();
  });
});
