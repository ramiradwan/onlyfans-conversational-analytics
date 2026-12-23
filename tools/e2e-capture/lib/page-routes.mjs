const fallbackRoutes = new WeakMap();

export async function temporaryPageRoute(page, url, handler) {
  // Keep the page interceptor installed while the context handles fallbacks.
  if (!fallbackRoutes.has(page)) {
    fallbackRoutes.set(page, page.route('**/*', route => route.fallback()));
  }
  await fallbackRoutes.get(page);
  await page.route(url, handler);
  return () => page.unroute(url, handler);
}
