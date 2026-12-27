import { within } from '@testing-library/react';
import { expect } from 'vitest';

const warning = 'If you turn on history and allow browser access, the extension can automatically make repeated requests '
  + 'to OnlyFans for earlier chats and messages. OnlyFans may treat these requests as a breach of its rules. '
  + 'Your account, payments and earnings could be at risk.';

export function expectHistoryConsent(dialog: ReturnType<typeof within>) {
  const purpose = dialog.getByText(/^Use older messages to see results sooner\./);
  const points = dialog.getByRole('list');
  expect([...points.children].map(item => item.textContent)).toEqual([
    'Read-only: it never sends messages or changes your account.',
    'Synced message history stays on this computer.',
    'Pause or turn it off at any time.',
  ]);
  const risk = dialog.getByText(warning);
  const consent = dialog.getByRole<HTMLInputElement>('checkbox', {
    name: 'I allow read-only syncing of my older messages to this computer.',
    description: warning,
  });
  expect(dialog.getAllByRole('checkbox')).toHaveLength(1);
  expect(purpose.compareDocumentPosition(points) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  expect(points.nextElementSibling).toBe(risk);
  expect(risk.compareDocumentPosition(consent) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  expect(consent.tabIndex).toBe(0);
  expect(consent.checked).toBe(false);
  return consent;
}
