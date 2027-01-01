import { Component, createRef, type ReactNode } from 'react';

import { fingerprint } from '../../utils/fingerprint';

type Props = { empty: boolean; children: ReactNode; inline?: boolean; placeholder?: ReactNode; keep?: boolean };
const controls = 'button, a[href], input, select, textarea, [tabindex]';

function name(node: Element) {
  const key = node.getAttribute('data-result-key') || node.getAttribute('data-scroll-container') ||
    node.getAttribute('data-reserved-region') || node.getAttribute('aria-label') ||
    node.getAttribute('aria-labelledby') || node.id || (node.matches('button, a[href]') ? node.textContent : null);
  return key ? fingerprint(key) : null;
}

// Measure only on the edge, before React removes the values. Never copy text,
// attributes, paths or elements from the outgoing result into the reservation.
// The slot is a `div`, so in a list it stands inside an item.
export class ResultSlot extends Component<Props> {
  private slot = createRef<HTMLDivElement>();
  private focused: string | null = null;
  private offsets = new Map<string, [number, number]>();

  getSnapshotBeforeUpdate(previous: Props) {
    const node = this.slot.current;
    if (!node || previous.empty || !this.props.empty) return null;
    const active = document.activeElement;
    this.focused = active && node.contains(active) ? name(active) ?? '' : null;
    node.querySelectorAll('*').forEach(item => {
      if (!item.scrollTop && !item.scrollLeft) return;
      const key = name(item);
      if (key) this.offsets.set(key, [item.scrollTop, item.scrollLeft]);
    });
    return node.getBoundingClientRect();
  }

  componentDidUpdate(previous: Props, _: unknown, size: DOMRect | null) {
    const node = this.slot.current!;
    if (size) {
      node.style.height = size.height + 'px';
      if (this.props.inline) node.style.width = size.width + 'px';
      if (this.focused !== null) {
        const held = { tabindex: '-1', role: 'group', 'aria-label': 'Updating' };
        for (const [key, value] of Object.entries(held)) node.setAttribute(key, value);
        node.focus({ preventScroll: true });
      }
    } else if (previous.empty && !this.props.empty) {
      const restoring = Boolean(node.style.height);
      node.style.height = node.style.width = '';
      node.removeAttribute('role');
      node.removeAttribute('aria-label');
      // A periodic refresh should not replay the introduction of a chart.
      for (const animation of node.getAnimations?.({ subtree: true }) ?? []) {
        if (!(animation instanceof CSSAnimation) || !restoring && animation.animationName === 'read-arrival') continue;
        if (animation.effect?.getTiming().iterations !== Infinity) animation.finish();
      }
      if (this.offsets.size) node.querySelectorAll('*').forEach(element => {
        const offsets = this.offsets.get(name(element) ?? '');
        if (offsets) [element.scrollTop, element.scrollLeft] = offsets;
      });
      if (this.focused && document.activeElement === node) {
        const matches = [...node.querySelectorAll<HTMLElement>(controls)].filter(item => name(item) === this.focused);
        if (matches.length === 1) matches[0].focus({ preventScroll: true });
      }
      // Until now a cover could take the focus and give it back.
      const release = () => node.removeAttribute('tabindex');
      if (document.activeElement === node) node.addEventListener('blur', release, { once: true });
      else release();
      this.offsets.clear();
      this.focused = null;
    }
  }

  render() {
    // Kept children show by themselves that their values are missing.
    const { empty, children, inline, placeholder, keep } = this.props;
    return <div ref={this.slot} data-result-slot="" aria-busy={empty || undefined}
      data-arriving={!empty && placeholder ? '' : undefined}
      style={{ minWidth: 0, display: inline ? 'inline-block' : 'flow-root' }}>
      {empty && !keep ? placeholder && <div aria-hidden="true" style={{ height: '100%', overflow: 'clip' }}>{placeholder}</div> : children}
    </div>;
  }
}
