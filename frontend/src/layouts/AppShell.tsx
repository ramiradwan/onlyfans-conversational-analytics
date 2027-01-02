import { Box } from '@mui/material';
import { useCallback, useState } from 'react';
import { Outlet, useLocation } from 'react-router-dom';

import { PageBoundary } from '@/components/ui/PageBoundary';
import { useOutOfReach } from '@/hooks/useInterrupted';
import { componentTokens } from '@/theme';

import { AppAppBar } from './AppAppBar';
import { AppDrawer } from './AppDrawer';
import { hasDesktopWindowControls } from './DesktopWindowControls';

const { desktopRailWidth, headerHeight, mobileDrawerWidth } = componentTokens.shell;

export function AppShell() {
  const statusBreakpoint = hasDesktopWindowControls() ? 'md' : 'sm';
  const [mobileOpen, setMobileOpen] = useState(false);
  const away = useOutOfReach();
  const { pathname } = useLocation();

  const handleDrawerToggle = useCallback(() => {
    setMobileOpen((isOpen) => !isOpen);
  }, []);

  const handleDrawerClose = useCallback(() => {
    setMobileOpen(false);
  }, []);

  return (
    <Box sx={{ bgcolor: 'background.default', display: 'flex', height: '100dvh', minHeight: 0,
      '--shell-header-height': { xs: `${headerHeight + componentTokens.FreshnessStatus.narrowRowHeight}px`, [statusBreakpoint]: `${headerHeight}px` } }}>
      <AppAppBar headerHeight={headerHeight} onDrawerToggle={handleDrawerToggle} />

      <AppDrawer
        drawerWidth={desktopRailWidth}
        headerHeight={headerHeight}
        mobileDrawerWidth={mobileDrawerWidth}
        mobileOpen={mobileOpen}
        onDrawerClose={handleDrawerClose}
      />

      <Box
        component="main"
        id="main-content"
        data-program-away={away ? '' : undefined}
        sx={{
          display: 'flex',
          flex: 1,
          flexDirection: 'column',
          height: '100dvh',
          minHeight: 0,
          minWidth: 0,
          overflow: 'hidden',
          pt: 'var(--shell-header-height)',
          '& [data-scroll-container], & [data-reading-viewport]': { scrollPaddingTop: '16px' },
          width: { sm: `calc(100% - ${desktopRailWidth}px)` },
        }}
      >
        <Box
          sx={{
            display: 'flex',
            flex: 1,
            flexDirection: 'column',
            minHeight: 0,
            minWidth: 0,
            overflow: 'hidden',
            pb: { xs: 2, sm: 1.5 },
            pt: { xs: 1, sm: 2.5 },
            px: { xs: 2, sm: 3, lg: 4 },
          }}
        >
          <PageBoundary key={pathname}><Outlet /></PageBoundary>
        </Box>
      </Box>
    </Box>
  );
}
