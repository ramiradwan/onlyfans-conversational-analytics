import { act } from '@testing-library/react';
import { expect, vi } from 'vitest';

const live = '[aria-live], [role="status"], [role="alert"]';

/** Collects what a screen reader says about changes in the page. */
export function announcements() {
  const said: string[] = [];
  const add = (node: Node | null, text: string | null) => {
    const element = node instanceof Element ? node : node?.parentElement;
    if (!text?.trim() || !element?.isConnected || element.closest('[aria-hidden="true"], [inert]')) return;
    const region = element.closest(live);
    if (region && region.getAttribute('aria-live') !== 'off') said.push(text.trim());
  };
  const observer = new MutationObserver(changes => {
    for (const { type, target, addedNodes } of changes) {
      if (type === 'characterData') add(target, target.textContent);
      for (const node of addedNodes) {
        // Some screen readers also read a region that arrives with its text.
        if (node instanceof Element && !node.closest(live)) node.querySelectorAll(live).forEach(region => add(region, region.textContent));
        else add(node, node.textContent);
      }
    }
  });
  observer.observe(document.body, { characterData: true, childList: true, subtree: true });
  return { said, stop: () => observer.disconnect() };
}

export const pass = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });

/** The page without the waiting words, which have to stand in boxes that take no height. */
function aroundWords(words: string) {
  const page = document.body.cloneNode(true) as HTMLElement;
  const originals = [...document.body.querySelectorAll('*')];
  page.querySelectorAll('*').forEach((copy, index) => {
    const height = () => getComputedStyle(originals[index]).height;
    if (copy.matches('p, h6') && height() === '0px') copy.replaceChildren();
    // The bar turns visible in its place. Its box may change in nothing else.
    if (copy.querySelector(':scope > [role="progressbar"]')) copy.className = height();
  });
  expect(page.textContent).not.toContain(words);
  return page.innerHTML;
}

/**
 * Follows one long gap: silent at first, one sentence after 2 seconds, and nothing more however long it takes.
 * A page with a line of its own for the words passes what stands around that line.
 */
export async function longGap(words: string, said: string[], around = () => aroundWords(words)) {
  const shown = () => document.body.textContent!.includes(words);
  expect(shown()).toBe(false);
  await pass(1900);
  expect(shown()).toBe(false);
  expect(said).toEqual([]);
  const before = around();
  await pass(100);
  expect(shown()).toBe(true);
  expect(around()).toBe(before);
  const page = document.body.innerHTML;
  await pass(28_000);
  expect(document.body.innerHTML).toBe(page);
  expect(said).toEqual([words]);
}
