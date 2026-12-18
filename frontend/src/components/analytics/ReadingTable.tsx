import { Table, TableCell, TableHead, TableRow } from '@mui/material';
import type { ReactNode } from 'react';

// Keep the column headers for assistive technology when rows stack on small screens.
export function ReadingTable({ title, labels, children }: { title: string; labels: string[]; children: ReactNode }) {
  return <Table stickyHeader size="small" aria-label={title} sx={theme => ({
    '& .MuiTableCell-head': { overflowWrap: 'normal', wordBreak: 'normal' },
    '& .MuiTableCell-body:first-of-type': { maxWidth: '16rem', overflowWrap: 'anywhere' },
    [theme.breakpoints.down('sm')]: {
      // The All topics dialog keeps its keyboard-scrollable table and sticky headings.
      '[role="dialog"] &': {
        width: 'max-content',
        minWidth: '100%',
        '& th, & td button': { whiteSpace: 'nowrap' },
        '& td:last-of-type': { px: 0.5 },
        '& .MuiTableCell-body:first-of-type': {
          minWidth: 'min(10rem, 100cqi)', maxWidth: 'min(16rem, 100cqi)', overflowWrap: 'break-word',
        },
      },
      '&:not([role="dialog"] *)': {
        display: 'block',
        '& thead': { position: 'absolute', clipPath: 'inset(50%)', width: '1px', height: '1px', overflow: 'hidden' },
        '& tbody, & tbody tr': { display: 'block' },
        '& tbody tr': { borderBottom: 1, borderColor: 'divider', py: 1 },
        '& tbody .MuiTableCell-body': {
          display: 'grid', gridTemplateColumns: 'minmax(0, 1fr) minmax(0, 1fr)', gap: 1,
          alignItems: 'baseline', border: 0, px: 0, py: 0.5, textAlign: 'left', overflowWrap: 'anywhere',
          '&:first-of-type': { maxWidth: 'none' },
          '& > *': { gridColumn: 2, minWidth: 0 },
          ...Object.fromEntries(labels.map((label, index) => [`&:nth-of-type(${index + 1})::before`, {
            content: JSON.stringify(label) + ' / ""', color: 'text.secondary', typography: 'body2',
          }])),
        },
      },
    },
  })}>
    <TableHead><TableRow>{labels.map(label => <TableCell key={label} scope="col">{label}</TableCell>)}</TableRow></TableHead>
    {children}
  </Table>;
}
