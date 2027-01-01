import CalendarMonthOutlinedIcon from '@mui/icons-material/CalendarMonthOutlined';
import { Box, Button, Chip, Popover, Stack, TextField, Typography, styled } from '@mui/material';
import { type FormEvent, useEffect, useId, useState } from 'react';

import { allTime, type AnalyticsDateRange, formatCalendarDate, formatCalendarRange, lastMonth, rangeDates } from '../../analytics';
import { useInterrupted } from '../../hooks/useInterrupted';

const DateFields = styled(Box)(({ theme }) => ({
  display: 'grid',
  gap: theme.spacing(1.5),
  gridTemplateColumns: 'repeat(2, minmax(0, 1fr))',
}));

const DateField = styled(TextField)({
  '& input::-webkit-calendar-picker-indicator': { display: 'none' },
});

export interface AnalyticsFilterRowProps {
  /** Null until Analytics knows which dates it opens on. */
  value: AnalyticsDateRange | null;
  onApply(range: AnalyticsDateRange): void;
}

const presets: { label: string; range: AnalyticsDateRange }[] = [
  { label: 'Last 30 days', range: lastMonth },
  { label: 'Last 90 days', range: { days: 90 } },
  { label: 'All time', range: allTime },
];

function presetOf(range: AnalyticsDateRange) {
  return presets.find((preset) => 'days' in range
    ? 'days' in preset.range && preset.range.days === range.days
    : preset.range === allTime && !range.startDate && !range.endDate);
}

function rangeLabel(range: AnalyticsDateRange): string {
  const preset = presetOf(range);
  if (preset) return preset.label;
  const { startDate, endDate } = rangeDates(range);
  if (startDate && endDate) return formatCalendarRange(startDate, endDate);
  return startDate ? `From ${formatCalendarDate(startDate)}` : `Through ${formatCalendarDate(endDate)}`;
}

/** Current date range with a popover for quick ranges and custom dates. */
export function AnalyticsFilterRow({ value, onApply }: AnalyticsFilterRowProps) {
  const [draft, setDraft] = useState(() => rangeDates(value));
  const [anchor, setAnchor] = useState<HTMLElement | null>(null);
  // Other dates empty every number until the program answers.
  const interrupted = useInterrupted();
  const open = anchor !== null;
  const popoverId = useId();
  const titleId = useId();
  const errorId = useId();

  useEffect(() => setDraft(rangeDates(value)), [value]);

  const close = () => {
    setDraft(rangeDates(value));
    setAnchor(null);
  };

  const apply = (range: AnalyticsDateRange) => {
    if (interrupted) return;
    setDraft(rangeDates(range));
    onApply(range);
    setAnchor(null);
  };

  const reversed = Boolean(draft.startDate && draft.endDate && draft.startDate > draft.endDate);
  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!reversed) apply(draft);
  };

  return (
    <Stack direction="row" spacing={1.5} useFlexGap sx={{ alignItems: 'center', flexWrap: 'wrap', minWidth: 0 }}>
      <Stack spacing={0.25} sx={{ flex: { xs: 1, md: '0 1 auto' }, minWidth: 0, textAlign: { xs: 'left', md: 'right' } }}>
        <Typography variant="caption" sx={{ color: 'text.secondary', lineHeight: 1.2 }}>{value ? 'Date range' : '\u00a0'}</Typography>
        <Typography variant="body2" sx={{ fontVariantNumeric: 'tabular-nums', overflowWrap: 'anywhere' }}>{value ? rangeLabel(value) : '\u00a0'}</Typography>
      </Stack>
      <Button
        aria-controls={open ? popoverId : undefined}
        aria-expanded={open}
        aria-haspopup="dialog"
        disabled={interrupted}
        onClick={(event) => setAnchor(event.currentTarget)}
        size="small"
        startIcon={<CalendarMonthOutlinedIcon />}
        type="button"
        variant="outlined"
      >
        Change dates
      </Button>

      <Popover
        anchorEl={anchor}
        anchorOrigin={{ horizontal: 'right', vertical: 'bottom' }}
        id={popoverId}
        onClose={close}
        open={open}
        slotProps={{
          paper: {
            'aria-labelledby': titleId,
            role: 'dialog',
            sx: { maxWidth: 'calc(100vw - 32px)', mt: 1, p: 2, width: 360 },
          },
        }}
        transformOrigin={{ horizontal: 'right', vertical: 'top' }}
      >
        <Stack component="form" onSubmit={submit} aria-label="Analytics filters" spacing={2}>
          <Typography component="h2" id={titleId} variant="subtitle2">Show messages from</Typography>
          <Stack direction="row" spacing={1} useFlexGap sx={{ flexWrap: 'wrap' }}>
            {presets.map((preset) => {
              const selected = value !== null && presetOf(value) === preset;
              return (
                <Chip
                  aria-pressed={selected}
                  color={selected ? 'primary' : 'default'}
                  disabled={interrupted}
                  key={preset.label}
                  label={preset.label}
                  onClick={() => apply(preset.range)}
                  variant={selected ? 'filled' : 'outlined'}
                />
              );
            })}
          </Stack>
          <DateFields role="group" aria-label="Date range">
            <DateField
              type="date"
              size="small"
              label="Start date"
              value={draft.startDate}
              onChange={(event) => setDraft((current) => ({ ...current, startDate: event.target.value }))}
              slotProps={{ inputLabel: { shrink: true } }}
            />
            <DateField
              type="date"
              size="small"
              label="End date"
              error={reversed}
              value={draft.endDate}
              onChange={(event) => setDraft((current) => ({ ...current, endDate: event.target.value }))}
              slotProps={{ inputLabel: { shrink: true }, htmlInput: { 'aria-describedby': reversed ? errorId : undefined } }}
            />
            <Typography id={errorId} variant="caption" color="error" sx={{ gridColumn: '1 / -1', visibility: reversed ? 'visible' : 'hidden' }}>
              Choose a valid date range.
            </Typography>
          </DateFields>
          <Stack direction="row" spacing={1} sx={{ justifyContent: 'flex-end' }}>
            <Button onClick={close} type="button">Cancel</Button>
            <Button type="submit" variant="contained" disabled={interrupted || reversed}>Apply</Button>
          </Stack>
        </Stack>
      </Popover>
    </Stack>
  );
}
