import {readFileSync, readdirSync} from 'node:fs';
import {resolve} from 'node:path';
import {expect, it} from 'vitest';
import * as protocol from '../src/protocol/parse';

const root = resolve(process.cwd(), '..', 'shared/fixtures/protocol/v2/catchup');
for (const file of readdirSync(root)) {
  const value = JSON.parse(readFileSync(resolve(root, file), 'utf8'));
  it(`accepts catch-up fixture ${file}`, () => {
    if (value.type?.startsWith('state.') || value.type === 'bridge.session') expect(protocol.parseBrainToBridgeMessage(value, {catchupFreshness: true})).toBeTruthy();
    else if (value.type === 'bridge.hello') expect(protocol.parseBridgeToBrainMessage(value)).toBeTruthy();
    else if (value.type === 'agent.session') expect(protocol.parseBrainToAgentMessage(value)).toBeTruthy();
    else if (value.type) expect(protocol.parseAgentToBrainMessage(value)).toBeTruthy();
    else if (value.operation === 'capture.state.report') expect(protocol.parseCaptureStateReportRequest(value)).toBeTruthy();
    else if (value.operation === 'history.check.begin') expect(protocol.parseHistoryCheckBeginRequest(value)).toBeTruthy();
    else if (value.result) expect(protocol.parseHistoryCheckBeginResponse(value)).toBeTruthy();
    else expect(protocol.parseCaptureStateReportResponse(value)).toBeTruthy();
  });
}

it('keeps the default strict parser on old shapes', () => {
  for (const kind of ['state.snapshot', 'state.delta']) {
    const oldValue: unknown = JSON.parse(readFileSync(resolve(root, `old-${kind}.json`), 'utf8'));
    const newValue: unknown = JSON.parse(readFileSync(resolve(root, `${kind}.json`), 'utf8'));
    expect(protocol.parseBrainToBridgeMessage(oldValue)).toBeTruthy();
    expect(() => protocol.parseBrainToBridgeMessage(newValue)).toThrow();
  }
});

it('allows a reason only when a chat loses its coverage', () => {
  const delta = JSON.parse(readFileSync(resolve(root, 'evidence-1.json'), 'utf8'));
  const inventory = delta.payload.change.evidence;
  inventory.omitted_chat_count = 0;
  expect(protocol.parseAgentToBrainMessage(delta)).toBeTruthy();
  inventory.omitted_chat_count = -1;
  expect(() => protocol.parseAgentToBrainMessage(delta)).toThrow();
  const head = { type: 'conversation.head_reconciled', generation_id: inventory.generation_id,
    conversation_id: 'a', reconciled_through: null, unread_reason: 'gone' };
  delta.payload.change.evidence = head;
  expect(protocol.parseAgentToBrainMessage(delta)).toBeTruthy();
  delta.payload.change.evidence = { ...head, reconciled_through: '2026-09-29T00:00:00Z' };
  expect(() => protocol.parseAgentToBrainMessage(delta)).toThrow();
});

it('limits the chats requested with a check grant', () => {
  const grant = JSON.parse(readFileSync(resolve(root, 'history.check.granted.json'), 'utf8'));
  const request = JSON.parse(readFileSync(resolve(root, 'history.check.begin.json'), 'utf8'));
  expect(protocol.parseHistoryCheckBeginRequest({ ...request, include_owed_chats: true, coverage_generation_id: grant.check_id })).toBeTruthy();
  const owed_chats = Array.from({ length: 100 }, (_, id) => ({ conversation_id: String(id), platform_user_id: null }));
  expect(protocol.parseHistoryCheckBeginResponse({ ...grant, owed_chats })).toBeTruthy();
  expect(() => protocol.parseHistoryCheckBeginResponse({ ...grant, owed_chats: [...owed_chats, owed_chats[0]] })).toThrow();
});
