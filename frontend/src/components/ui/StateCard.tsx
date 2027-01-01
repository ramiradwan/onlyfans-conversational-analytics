import HistoryOutlined from '@mui/icons-material/HistoryOutlined';
import { Box, Paper, Typography, styled } from '@mui/material';
import type { Ref } from 'react';

import { FailureIcon } from './FailureIcon';
import { quiet, usePageStatus, type PageStatus } from '../../hooks/usePageStatus';

const Card = styled(Paper)(({ theme }) => ({
  alignContent: 'start',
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
  /** What the header says in any case, because it concerns more than this page. */
  status?: PageStatus;
  ref?: Ref<HTMLDivElement>;
}

/** The card in place of content that can't be shown. */
export function StateCard({ title, body, kind = 'failure', status, ref }: StateCardProps) {
  const failure = kind === 'failure';
  usePageStatus(status ?? (failure ? quiet : null));
  return (
    <Card ref={ref} data-visual="state-card" role={failure ? 'alert' : 'status'} tabIndex={-1}>
      <Tile aria-hidden="true" sx={failure ? { bgcolor: 'surface.feedback.warning.fill' }
        : { bgcolor: 'surface.recency.recent.fill', color: 'surface.recency.recent.note' }}>
        {failure ? <FailureIcon fontSize="small" /> : <HistoryOutlined fontSize="small" />}
      </Tile>
      <Typography component="h2" variant="h6">{title}</Typography>
      {body && <Typography variant="body2" sx={{ color: 'text.secondary' }}>{body}</Typography>}
    </Card>
  );
}
