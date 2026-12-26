export function formatCount(value: number): string {
  return new Intl.NumberFormat(undefined, { maximumFractionDigits: 0 }).format(value);
}
export function formatDecimal(value: number | null, fractionDigits = 1): string {
  if (value === null) return 'Unavailable';
  return new Intl.NumberFormat(undefined, {
    minimumFractionDigits: fractionDigits,
    maximumFractionDigits: fractionDigits,
  }).format(value);
}

export function formatRatioPercent(value: number | null, fractionDigits = 0): string {
  if (value === null) return 'Unavailable';
  return new Intl.NumberFormat(undefined, {
    style: 'percent',
    minimumFractionDigits: fractionDigits,
    maximumFractionDigits: fractionDigits,
  }).format(value);
}

export function formatPercentValue(value: number | null, fractionDigits = 1): string {
  if (value === null) return 'Unavailable';
  return new Intl.NumberFormat(undefined, {
    minimumFractionDigits: fractionDigits,
    maximumFractionDigits: fractionDigits,
  }).format(value) + '%';
}

/** The score with the two decimals that are shown. The number and the tone both come from it, so they agree. */
function shownScore(value: number): number {
  return Math.sign(value) * Math.round(Math.abs(value) * 100) / 100;
}

export function formatSentimentScore(value: number | null): string {
  if (value === null) return 'Unavailable';
  const score = shownScore(value);
  const magnitude = new Intl.NumberFormat(undefined, {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  }).format(Math.abs(score));
  if (score > 0) return '+' + magnitude;
  if (score < 0) return '−' + magnitude;
  return magnitude;
}

export type SentimentPolarity = 'positive' | 'neutral' | 'negative';

export function sentimentPolarity(value: number): SentimentPolarity {
  const score = shownScore(value);
  if (score > 0.05) return 'positive';
  if (score < -0.05) return 'negative';
  return 'neutral';
}

const toneWords = { positive: 'Positive', neutral: 'Neutral', negative: 'Negative' } as const;

export function sentimentLabel(value: number | null) {
  return value === null ? 'Unavailable' : toneWords[sentimentPolarity(value)];
}

const sizeNumber = new Intl.NumberFormat(undefined, { maximumFractionDigits: 2 });
export function formatFileSize(bytes: number) {
  if (bytes > 0 && bytes < 10_000) return '<' + sizeNumber.format(0.01) + ' MB';
  return bytes >= 1_000_000_000 ? sizeNumber.format(bytes / 1_000_000_000) + ' GB'
    : sizeNumber.format(bytes / 1_000_000) + ' MB';
}

const messageTime = new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'short' });
export function formatMessageTime(value: string | null | undefined) {
  if (!value) return '';
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? '' : messageTime.format(date);
}

export function formatDateLabel(value: string, timeZone?: string): string {
  return new Intl.DateTimeFormat(undefined, {
    timeZone,
    month: 'short',
    day: 'numeric',
    year: 'numeric',
  }).format(new Date(value));
}

export function formatDurationFromSeconds(value: number | null): string {
  if (value === null) return 'Unavailable';
  if (value < 60) return formatDecimal(value, 0) + ' sec';
  return formatDecimal(value / 60, 1) + ' min';
}

/** Keeps locale-specific percent placement and spacing intact while styling the unit. */
export function formatRatioPercentParts(value: number, fractionDigits = 0, locales?: Intl.LocalesArgument): Intl.NumberFormatPart[] {
  return new Intl.NumberFormat(locales, {
    style: 'percent', minimumFractionDigits: fractionDigits, maximumFractionDigits: fractionDigits,
  }).formatToParts(value);
}

/** The product's existing minute label, separated without changing its wording. */
export function formatMinutesParts(value: number): Intl.NumberFormatPart[] {
  return [
    ...new Intl.NumberFormat(undefined, { minimumFractionDigits: 1, maximumFractionDigits: 1 }).formatToParts(value),
    { type: 'literal', value: ' ' }, { type: 'unit', value: 'min' },
  ];
}
