import InfoOutlined from '@mui/icons-material/InfoOutlined';
import { Typography } from '@mui/material';

export function StoredVersionNote() {
  return (
    <Typography component="span" role="note" variant="caption" color="text.secondary"
      sx={{ display: 'flex', alignItems: 'flex-start', gap: 0.75, mt: 0.75, overflowWrap: 'anywhere' }}>
      <InfoOutlined aria-hidden sx={{ fontSize: '1.25em', mt: '0.125em' }} />
      A later copy differed. Showing the first saved copy.
    </Typography>
  );
}
