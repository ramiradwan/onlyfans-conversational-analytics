import ErrorOutlineRounded from '@mui/icons-material/ErrorOutlineRounded';
import type { SvgIconProps } from '@mui/material';

/** The one mark of a line that says what went wrong. */
export function FailureIcon(props: SvgIconProps) {
  return <ErrorOutlineRounded aria-hidden color="warning" {...props} />;
}
