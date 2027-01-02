import { Stack, Typography } from '@mui/material';
import { Component, type ReactNode } from 'react';

import { ReadSign } from './Missing';
import { failureTitle, type Failure } from '../../services/startupCopy';

// A page that fails again within this time isn't loaded again.
const AGAIN_AFTER = 10 * 60_000;

function loadAgain(path: string) {
  try {
    const key = 'page-loaded-again:' + path;
    if (Date.now() - Number(sessionStorage.getItem(key)) < AGAIN_AFTER) return false;
    sessionStorage.setItem(key, String(Date.now()));
  } catch { return false; }
  window.location.reload();
  return true;
}

/** The class of an error and the script file, line and column that raised it. Its text and the address of a page can hold
 * anything, so they stay here. */
function raisedBy(error: unknown) {
  if (!(error instanceof Error)) return undefined;
  const place = error.stack?.split('\n').map(line => /^\s*at .*?([\w.-]+\.js:\d+:\d+)\)?$/.exec(line)?.[1]).find(Boolean);
  return [error.name, place].filter(Boolean).join(' ');
}

/** Loads a page once more when it can't be drawn, and then says so in its place. Everything around it keeps working. */
export class PageBoundary extends Component<{ children: ReactNode }, { failed: boolean; failure: Failure | null }> {
  override state: { failed: boolean; failure: Failure | null } = { failed: false, failure: null };

  static getDerivedStateFromError() { return { failed: true }; }

  override componentDidCatch(error: unknown) {
    if (loadAgain(window.location.pathname)) return;
    this.setState({ failure: { missing: 'page', recovery: 'invalid', answer: 'page_failed', since: Date.now(), raised: raisedBy(error) } });
  }

  override render() {
    const { failed, failure } = this.state;
    if (!failed) return this.props.children;
    return failure && <Stack direction="row" sx={{ alignItems: 'center', '#root > &': { p: 3 } }}>
      <Typography component="h1" variant="h4">{failureTitle(failure)}</Typography>
      <ReadSign failure={failure} />
    </Stack>;
  }
}
