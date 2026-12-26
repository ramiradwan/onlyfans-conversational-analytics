import { useShownPageStatus } from '../src/hooks/usePageStatus';

const place = 'page-status';

/** Shows what the open page tells the header, for a test that opens the page without the header. */
export function PageHeader() {
  const { label, sentence, icon } = useShownPageStatus() ?? {};
  return <p role="status" aria-live="polite" data-testid={place} data-icon={icon} title={sentence}>{label}</p>;
}

/** What a page that failed leaves in the header, where the status of the messages would be wrong. */
export const emptyHeader = { label: '', sentence: '', icon: 'ring' };

export function pageStatus() {
  const { textContent, title, dataset } = document.querySelector<HTMLElement>(`[data-testid="${place}"]`)!;
  return { label: textContent, sentence: title, icon: dataset.icon };
}
