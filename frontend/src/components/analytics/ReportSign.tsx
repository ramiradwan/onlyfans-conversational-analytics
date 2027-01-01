import { createContext, useContext } from 'react';
import { createPortal } from 'react-dom';

import type { Failure } from '../../services/startupCopy';
import { ReadSign } from '../ui/Missing';

// The workspace owns the page title. Its reader owns the failure.
export const ReportTitle = createContext<HTMLSpanElement | null>(null);

export function ReportSign({ failure, retained }: { failure: Failure | null; retained?: boolean }) {
  const title = useContext(ReportTitle);
  const sign = <ReadSign failure={failure} retained={retained} />;
  return title ? createPortal(sign, title) : sign;
}
