import ErrorOutlineRounded from '@mui/icons-material/ErrorOutlineRounded';
import { Typography, type TypographyProps } from '@mui/material';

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
