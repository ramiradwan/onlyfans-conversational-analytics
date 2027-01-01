import type { CSSProperties } from 'react';

type Stroke = 'number' | 'text' | 'picture' | 'bar' | 'message';
interface Props {
  kind: Stroke;
  width?: string | number;
  height?: string | number;
  step?: number;
  radius?: number;
  reverse?: boolean;
  outgoing?: boolean;
  lines?: readonly number[];
}

/** One geometry for a value throughout the read, including the pause between attempts. */
export function ReadShape({ kind, step, width, height, radius, reverse, outgoing, lines }: Props) {
  const style = { width, height, borderRadius: radius, '--step': step, '--direction': reverse ? '270deg' : undefined } as CSSProperties;
  return <span aria-hidden="true" data-placeholder={kind} data-outgoing={outgoing || undefined} style={style}>
    {lines?.map((size, index) => <i key={index} style={{ width: size + '%' }} />)}
  </span>;
}

/** Symmetric about zero. No point of the ribbon represents a measurement. */
export function ChartShape({ id, x, y, width }: { id: string; x: number; y: number; width: number }) {
  return <g aria-hidden="true" data-placeholder="chart" transform={`translate(${x} ${y}) scale(${width / 700} 1)`}>
    <defs><linearGradient id={id}>
      {[0, 0.2, 0.8, 1].map(offset => <stop key={offset} offset={offset} stopColor="var(--mist)" stopOpacity={offset === 0 || offset === 1 ? 0 : 1} />)}
    </linearGradient></defs>
    <path d="M0 -19 C110 -35 150 -10 260 -22 S405 -34 480 -23 S620 -14 700 -21 V21 C620 14 555 12 480 23 S370 34 260 22 S110 35 0 19 Z"
      fill={`url(#${id})`} />
  </g>;
}
