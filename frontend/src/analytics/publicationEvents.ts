export type SubscribePublications = (changed: () => void, reconnected?: () => void, reportChanged?: () => void) => () => void;

export const subscribeAnalyticsPublications: SubscribePublications = (changed, reconnected, reportChanged) => {
  if (typeof EventSource === 'undefined') return () => {};
  const stream = new EventSource('/api/v1/insights/events');
  let opened = false;
  const onOpen = () => {
    if (opened) reconnected?.();
    opened = true;
  };
  stream.addEventListener('open', onOpen);
  stream.addEventListener('analytics-changed', changed);
  if (reportChanged) stream.addEventListener('findings-changed', reportChanged);
  return () => {
    stream.removeEventListener('open', onOpen);
    stream.removeEventListener('analytics-changed', changed);
    if (reportChanged) stream.removeEventListener('findings-changed', reportChanged);
    stream.close();
  };
};
