import { Box } from '@mui/material';
import { createContext, useCallback, useContext, useEffect, useLayoutEffect, useMemo, useRef, type ReactNode } from 'react';

const cell = { gridArea: '1 / 1', minWidth: 0 };

const Cover = createContext({ covered: false, takeFocus: () => {} });

/** Whether a cover stands over this part. */
export const useCovered = () => useContext(Cover).covered;

/**
 * Whether a menu or dialog of the content is open. It stands outside the content, so it closes under a cover and opens
 * again after it.
 */
export function useOpenUncovered(open: boolean) {
  const { covered, takeFocus } = useContext(Cover);
  const closed = open && covered;
  // By now the closed dialog has let go of the focus.
  useEffect(() => { if (closed) takeFocus(); }, [closed, takeFocus]);
  return open && !covered;
}

/**
 * Shows the cover over content that stays mounted, so the content comes back as it was, with the focus where it was.
 * With `fill`, the content takes the height that is left and scrolls inside it.
 */
export function Covered({ cover, fill = false, children }: { cover: ReactNode; fill?: boolean; children: ReactNode }) {
  const covered = Boolean(cover);
  const front = useRef<HTMLDivElement>(null);
  const content = useRef<HTMLDivElement>(null);
  const last = useRef<HTMLElement | null>(null);
  const back = useRef<HTMLElement | null>(null);
  const takeFocus = useCallback(() => {
    back.current = last.current;
    front.current?.focus({ preventScroll: true });
  }, []);
  useLayoutEffect(() => {
    if (covered) {
      if (content.current?.contains(document.activeElement)) takeFocus();
      return;
    }
    // The removed cover had the focus if nothing has it now. A place that is still hidden can't take it until a later render.
    if (document.activeElement === document.body) back.current?.focus({ preventScroll: true });
    if (document.activeElement !== document.body) back.current = null;
  });
  const outer = useContext(Cover);
  const own = useMemo(() => ({ covered, takeFocus }), [covered, takeFocus]);
  return (
    <Box sx={{ display: 'grid', gridTemplateColumns: 'minmax(0, 1fr)', ...(fill && { flex: 1, minHeight: 0, gridTemplateRows: 'minmax(0, 1fr)' }) }}>
      {covered && (
        <Box ref={front} tabIndex={-1} sx={{ ...cell, alignSelf: 'start', position: 'sticky', top: fill ? 0 : '5rem' }}>
          {cover}
        </Box>
      )}
      {/* Reserved regions set their content visible, which shows through a hidden parent. */}
      <Box ref={content} inert={covered}
        onFocusCapture={({ currentTarget, target }) => { if (currentTarget.contains(target)) last.current = target; }}
        sx={{ ...cell, ...(covered && { visibility: 'hidden', '& *': { visibility: 'hidden' } }) }}>
        <Cover value={outer.covered ? outer : own}>{children}</Cover>
      </Box>
    </Box>
  );
}
