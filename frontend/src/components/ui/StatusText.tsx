import { Box, type BoxProps, type Theme } from '@mui/material';

import { ReadShape } from './ReadShape';
import type { StatusTone } from './StatusChip';
import { componentTokens } from '../../theme/generated/tokens';

const { dotSize } = componentTokens.StatusChip;
const cell = { gridArea: '1 / 1', paddingInlineStart: `calc(${dotSize}px + 0.5em)` };

/** What something does right now, as text with a dot. It looks like nothing to press, because there is nothing to press.
 * The text stands at the end of its place, or at the start where the surroundings set `--status-align: start`. */
export function StatusText({ label, labels = [], tone = 'default', sx, ...props }: Omit<BoxProps<'span'>, 'children' | 'component'> & {
  /** Null keeps only the place. */
  label: string | null;
  /** Every label this can show. The place holds the widest, so a new label moves nothing. */
  labels?: readonly string[];
  tone?: StatusTone;
}) {
  return (
    <Box component="span" {...props} sx={[
      { display: 'inline-grid', gridTemplateColumns: 'minmax(0, max-content)',
        alignItems: 'center', justifyItems: 'var(--status-align, end)', color: 'text.secondary', typography: 'body2' },
      ...(Array.isArray(sx) ? sx : [sx]),
    ]}>
      {/* CSS text, so the other labels stay out of the page text and the accessibility tree. */}
      {labels.map(text => <Box aria-hidden component="span" key={text}
        sx={{ ...cell, visibility: 'hidden', '&::before': { content: `${JSON.stringify(text)} / ""` } }} />)}
      {/* A new label is a new element. The same one would count as moved, because its start follows the width of the text. */}
      {label === null && <Box component="span" sx={{ ...cell, alignSelf: 'center' }}><ReadShape kind="text" width="4rem" /></Box>}
      {label !== null && <Box component="span" key={label} sx={{
        ...cell,
        position: 'relative',
        '&::before': {
          content: '""',
          position: 'absolute',
          insetInlineStart: 0,
          top: `calc(0.5lh - ${dotSize / 2}px)`,
          width: dotSize,
          height: dotSize,
          borderRadius: '50%',
          bgcolor: (theme: Theme) => tone === 'default' ? theme.vars.palette.text.disabled : theme.vars.palette[tone].main,
        },
      }}>{label}</Box>}
    </Box>
  );
}
