import { ThemeProvider } from '@mui/material/styles';
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import {
  RecurringReportProgressCard,
  type RecurringReportProgressProps,
} from '../src/components/analytics/RecurringReportProgress';
import { theme } from '../src/theme';

const alpha = { id: 'alpha', phrase: 'studio workshop', supporters: 4 };
const beta = { id: 'beta', phrase: 'gallery display', supporters: 3 };
const gamma = { id: 'gamma', phrase: 'Tuesday class', supporters: 2 };

function card(props: Partial<RecurringReportProgressProps> = {}) {
  return <ThemeProvider theme={theme}>
    <RecurringReportProgressCard scope="fictional-owner" liveStatus="Reading each message"
      steps={{
        unlock: { status: 'done', label: 'Full report unlocked', detail: 'On this computer' },
        files: { status: 'done', label: 'Analysis files ready' },
        scan: { status: 'done', label: 'Found 10,000 fan messages' },
        read: { status: 'current', label: 'Reading each message', detail: '4,210 read' },
        finish: { status: 'next', label: 'Finishing your report' },
      }}
      meter={{ label: '4,210 of 10,000 messages', progress: {
        now: 4210, total: 10_000, label: 'Messages processed', valueText: '4,210 of 10,000 messages processed',
      } }}
      findings={[alpha, beta, gamma]} onOpenPhrase={() => undefined} {...props} />
  </ThemeProvider>;
}

function order() {
  return within(screen.getByRole('list', { name: 'Phrases' })).getAllByRole('listitem')
    .map(row => row.getAttribute('data-finding-id'));
}

function advance(milliseconds: number) {
  act(() => vi.advanceTimersByTime(milliseconds));
}

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe('report progress card', () => {
  it('combines finished setup checks and renders the remaining stages, exact progress, real phrase actions, and the neutral footer', () => {
    const open = vi.fn();
    const all = vi.fn();
    render(card({ onOpenPhrase: open, onShowAll: all, totalFindings: 24 }));
    const panel = screen.getByRole('region', { name: 'Making your full report' });
    expect(panel.getAttribute('data-journey-state')).toBe('textanalysis.report_progress');
    expect(within(panel).getByText('The app reads your saved fan messages. Open any phrase to read it in context.')).toBeTruthy();
    const steps = within(screen.getByRole('list', { name: 'Progress' })).getAllByRole('listitem');
    expect(steps.map(step => step.getAttribute('data-step'))).toEqual(['files', 'scan', 'read', 'finish']);
    expect(steps[2]?.getAttribute('aria-current')).toBe('step');
    expect(screen.getByRole('status').textContent).toBe('Reading each message');
    expect(screen.getByText('42%')).toBeTruthy();
    const meter = screen.getByRole('progressbar', { name: 'Messages processed' });
    expect(meter.querySelector('span')?.style.transform).toBe('scaleX(0.421)');
    expect(meter.getAttribute('aria-valuenow')).toBe('4210');
    expect(meter.getAttribute('aria-valuemax')).toBe('10000');
    const row = screen.getByRole('button', { name: /studio workshop.*4 fans/ });
    expect(row.getAttribute('type')).toBe('button');
    expect(row.querySelector('[aria-hidden="true"] span')?.getAttribute('style')).toBe('width: 80%;');
    fireEvent.click(row);
    expect(open).toHaveBeenCalledWith('alpha');
    fireEvent.click(screen.getByRole('button', { name: 'Show all 24 so far' }));
    expect(all).toHaveBeenCalledOnce();
    expect(screen.getByText('Each fan counts once per phrase. Counts can still change.')).toBeTruthy();
    expect(screen.getByText('You can use the rest of the app meanwhile')).toBeTruthy();
    expect(screen.queryByText('Your messages stay on this computer')).toBeNull();
  });

  it('reserves the meter and early results without inventing a total or an openable phrase', () => {
    const recover = vi.fn();
    render(card({ meter: { label: '120 messages read so far', value: '120', hint: 'The total shows once every message is found' },
      findings: [], onShowAll: vi.fn(), recovery: { label: 'Check again', run: recover } }));
    expect(screen.queryByRole('progressbar')).toBeNull();
    expect(screen.getByText('120 messages read so far')).toBeTruthy();
    expect(screen.queryByRole('list', { name: 'Phrases' })).toBeNull();
    expect(screen.queryByRole('button', { name: /Show all/ })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Check again' }));
    expect(recover).toHaveBeenCalledOnce();
  });

  it('allows opening the verified report even when its preview fits all findings', () => {
    const all = vi.fn();
    render(card({ findings: [alpha], onShowAll: all }));
    fireEvent.click(screen.getByRole('button', { name: 'Open report so far' }));
    expect(all).toHaveBeenCalledOnce();
  });

  it('updates live counts immediately and limits re-ranking to once every four seconds', () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'performance'] });
    const view = render(card());
    view.rerender(card({ findings: [{ ...beta, supporters: 6 }, alpha, gamma] }));
    expect(order()).toEqual(['alpha', 'beta', 'gamma']);
    expect(screen.getByRole('button', { name: /gallery display.*6 fans/ })
      .querySelector('[aria-hidden="true"] span')?.getAttribute('style')).toBe('width: 60%;');
    advance(3999);
    expect(order()).toEqual(['alpha', 'beta', 'gamma']);
    advance(1);
    expect(order()).toEqual(['beta', 'alpha', 'gamma']);
    view.rerender(card({ findings: [{ ...gamma, supporters: 18 }, beta, alpha] }));
    advance(3999);
    expect(order()).toEqual(['beta', 'alpha', 'gamma']);
    advance(1);
    expect(order()).toEqual(['gamma', 'beta', 'alpha']);
  });

  it('holds rank on pointer hover or keyboard focus and retires removed evidence immediately', () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'performance'] });
    const view = render(card());
    const early = screen.getByRole('region', { name: 'Early results' });
    const alphaButton = screen.getByRole('button', { name: /studio workshop/ });
    act(() => alphaButton.focus());
    fireEvent.pointerOver(early);
    view.rerender(card({ findings: [gamma, alpha, beta] }));
    advance(4000);
    expect(order()).toEqual(['alpha', 'beta', 'gamma']);
    fireEvent.pointerOut(early);
    expect(order()).toEqual(['alpha', 'beta', 'gamma']);
    act(() => alphaButton.blur());
    expect(order()).toEqual(['gamma', 'alpha', 'beta']);

    act(() => alphaButton.focus());
    view.rerender(card({ findings: [beta, gamma] }));
    expect(screen.queryByRole('button', { name: /studio workshop/ })).toBeNull();
    expect(order()).toEqual(['gamma', 'beta']);
    view.rerender(card({ scope: 'different-account', findings: [alpha] }));
    expect(order()).toEqual(['alpha']);
    advance(10_000);
    expect(order()).toEqual(['alpha']);
  });

  it('slides moved rows for 180 ms and changes position instantly with reduced motion', () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'performance'] });
    let reduceMotion = false;
    vi.stubGlobal('matchMedia', (media: string) => ({
      media, matches: reduceMotion && media === '(prefers-reduced-motion: reduce)',
      addListener: () => undefined, removeListener: () => undefined,
      addEventListener: () => undefined, removeEventListener: () => undefined,
    }));
    vi.spyOn(HTMLElement.prototype, 'offsetTop', 'get').mockImplementation(function (this: HTMLElement) {
      return this.parentElement ? Array.from(this.parentElement.children).indexOf(this) * 44 : 0;
    });
    const animate = vi.fn();
    const prior = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'animate');
    Object.defineProperty(HTMLElement.prototype, 'animate', { configurable: true, value: animate });
    try {
      const view = render(card());
      view.rerender(card({ findings: [beta, alpha, gamma] }));
      advance(4000);
      expect(order()).toEqual(['beta', 'alpha', 'gamma']);
      expect(animate).toHaveBeenCalledWith(
        [{ transform: 'translateY(44px)' }, { transform: 'translateY(0)' }],
        { duration: 180, easing: 'cubic-bezier(.2, 0, 0, 1)' },
      );
      animate.mockClear();
      reduceMotion = true;
      view.rerender(card({ findings: [gamma, beta, alpha] }));
      advance(4000);
      expect(order()).toEqual(['gamma', 'beta', 'alpha']);
      expect(animate).not.toHaveBeenCalled();
    } finally {
      if (prior) Object.defineProperty(HTMLElement.prototype, 'animate', prior);
      else Reflect.deleteProperty(HTMLElement.prototype, 'animate');
    }
  });
});
