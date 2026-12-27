import React, { Suspense } from 'react';
import { useRoutes, RouteObject } from 'react-router-dom';
import { useAppRoutes } from './useAppRoutes';
import { GlobalLoader } from '../common/GlobalLoader';
import { AppShell } from '../layouts/AppShell';

/**
 * This component defines the top-level routing structure.
 * It renders the persistent <AppShell /> layout and uses
 * the dynamic, role-based routes from useAppRoutes()
 * to render the correct view inside the shell's <Outlet />.
 */
export function AppRouter({ reopening = false }: { reopening?: boolean }) {
  // Get the routes array based on the user's role
  const appRoutes = useAppRoutes();

  // Define the top-level route structure
  const routes: RouteObject[] = [
    {
      path: '/*', // All routes are children of the AppShell
      element: <AppShell />,
      // Render the role-based routes inside the shell. A page that opens again has no content.
      children: reopening ? [{ path: '*', element: <GlobalLoader /> }] : appRoutes,
    },
  ];

  const element = useRoutes(routes);

  // Wrap the router in Suspense for lazy-loading views
  // and show a GlobalLoader as a fallback (Spec 13.0)
  return <Suspense fallback={<GlobalLoader />}>{element}</Suspense>;
}