import { MemoryRouter, SetupPrompt } from 'onlyfans-analytics-frontend';

import './card.module.css';

export function Dashboard() {
  return (
    <MemoryRouter>
      <SetupPrompt title="Set up your browser to see your message counts" />
    </MemoryRouter>
  );
}

export function Inbox() {
  return (
    <MemoryRouter>
      <SetupPrompt title="Set up your browser to see your conversations" />
    </MemoryRouter>
  );
}
