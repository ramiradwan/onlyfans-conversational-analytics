import ErrorOutlineRounded from '@mui/icons-material/ErrorOutlineRounded';
import HistoryOutlined from '@mui/icons-material/HistoryOutlined';
import { Box, Button, Paper, Typography, styled } from '@mui/material';
import type { Ref } from 'react';

import { StartupStatus } from './StartupStatus';
import { quiet, usePageStatus, type PageStatus } from '../../hooks/usePageStatus';
import { isFailure, keepsTrying, quitAndOpen } from '../../services/startupCopy';

const Card = styled(Paper)(({ theme }) => ({
  alignContent: 'center',
  overflowWrap: 'anywhere',
  alignSelf: 'center',
  display: 'grid',
  gap: theme.spacing(1),
  marginInline: 'auto',
  maxWidth: 640,
  minHeight: theme.spacing(22),
  padding: theme.spacing(3),
  width: '100%',
  ...theme.effects.cardBorder(theme),
}));

const Tile = styled(Box)(({ theme }) => ({
  borderRadius: `${theme.shape.borderRadius}px`,
  display: 'grid',
  height: 40,
  marginBottom: theme.spacing(0.5),
  placeItems: 'center',
  width: 40,
}));

export interface StateCardProps {
  title: string;
  /** What the title doesn't say yet. */
  body: string | null;
  /** `empty` stands for content that isn't there yet. The header has no status beside a failure. */
  kind?: 'failure' | 'empty';
  /** Only where the app doesn't try again by itself. */
  onRetry?: () => void;
  /** What the header says in any case, because it concerns more than this page. */
  status?: PageStatus;
  ref?: Ref<HTMLDivElement>;
}

/** The card in place of content that can't be shown: what is missing and what happens next. */
export function StateCard({ title, body, kind = 'failure', onRetry, status, ref }: StateCardProps) {
  const failure = kind === 'failure';
  usePageStatus(status ?? (failure ? quiet : null));
  return (
    <Card ref={ref} data-visual="state-card" role={failure ? 'alert' : 'status'} tabIndex={-1}>
      <Tile aria-hidden="true" sx={failure ? { bgcolor: 'surface.feedback.warning.fill', color: 'warning.main' }
        : { bgcolor: 'surface.recency.recent.fill', color: 'surface.recency.recent.note' }}>
        {failure ? <ErrorOutlineRounded fontSize="small" /> : <HistoryOutlined fontSize="small" />}
      </Tile>
      <Typography component="h2" variant="h6">{title}</Typography>
      {body && <Typography variant="body2" sx={{ color: 'text.secondary' }}>{body}</Typography>}
      {onRetry && (
        <Button onClick={onRetry} size="small" sx={{ justifySelf: 'start', mt: 1 }} variant="contained">
          Try again
        </Button>
      )}
    </Card>
  );
}

/** The card for a start of the app that failed. Its line says what failed, then what to do. */
export function StartupCard({ message, ...props }: { message: string } & Pick<StateCardProps, 'ref' | 'status'>) {
  const advice = [quitAndOpen, keepsTrying].find(line => message.endsWith(line)) ?? '';
  return <StateCard title={message.slice(0, message.length - advice.length).trim()} body={advice} {...props} />;
}

/** The start of the app in the place of what it brings: a line while it runs and the card once it failed. */
export function StartupState({ message }: { message: string }) {
  return isFailure(message) ? <StartupCard message={message} /> : <StartupStatus message={message} />;
}
