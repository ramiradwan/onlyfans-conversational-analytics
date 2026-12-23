import ErrorOutlineRounded from '@mui/icons-material/ErrorOutlineRounded';
import { Typography, type Theme, type TypographyProps } from '@mui/material';
import type { SystemStyleObject } from '@mui/system';

import { useLongGap } from '../../hooks/useStartupMessage';
import { quitAndOpen } from '../../services/startupCopy';

export function StartupText({ message }: { message: string }) {
  return <>{message.endsWith(quitAndOpen) && <ErrorOutlineRounded aria-hidden="true" color="warning"
    sx={{ fontSize: '1.2em', verticalAlign: 'text-bottom', mr: 0.75 }} />}{message}</>;
}

export function StartupStatus({ message, ...props }: TypographyProps & { message: string | null }) {
  return <Typography variant="body2" role="status" aria-live="polite" {...props}>
    {message && <StartupText message={message} />}
  </Typography>;
}

/** Says over an empty slot what is coming. The words take no space. */
export function WaitingWords({ renewing, children, silent, sx, ...props }: Omit<TypographyProps, 'sx'> & {
  renewing: boolean; silent?: boolean; sx?: SystemStyleObject<Theme>;
}) {
  const long = useLongGap(renewing);
  // The blank keeps the baseline that a row aligns to when the words come and go.
  return <Typography variant="body2" {...props} sx={{ height: 0, position: 'sticky', top: 0, zIndex: 1, '&::before': { content: '"\\200b" / ""' }, ...sx }}>
    <span aria-live={silent ? 'off' : 'polite'}>{long && children}</span>
  </Typography>;
}
