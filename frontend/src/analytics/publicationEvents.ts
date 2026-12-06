export type SubscribePublications = (changed: () => void, reconnected?: () => void) => () => void;

export const subscribeAnalyticsPublications: SubscribePublications = (changed, reconnected) => {
  if (typeof EventSource === 'undefined') return () => {};
  const stream = new EventSource('/api/v1/insights/events');
  let opened = false;
  const onOpen = () => {
    if (opened) reconnected?.();
    opened = true;
  };
  stream.addEventListener('open', onOpen);
  stream.addEventListener('analytics-changed', changed);
  return () => {
    stream.removeEventListener('open', onOpen);
    stream.removeEventListener('analytics-changed', changed);
    stream.close();
  };
};
