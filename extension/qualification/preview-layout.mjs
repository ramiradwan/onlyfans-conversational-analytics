import assert from 'node:assert/strict';

export const previewLayoutCases = [
  [1440, 16, 'light'], [1440, 16, 'dark'], [480, 16, 'dark'],
  ...[1440, 390, 320].flatMap(width => ['light', 'dark'].map(theme => [width, 32, theme])),
];

export function measurePreviewLayout(page) {
  return page.evaluate(() => {
    const rect = ({ x, y, width, height }) => ({ x: x + scrollX, y: y + scrollY, width, height });
    const regions = {
      header: '.onboarding-header', settings: '#open-options', main: 'main', stage: '.extension-stage',
      card: '#journey-card', icon: '#journey-icon', title: '#journey-title', body: '#journey-body',
      badge: '#journey-badge', metrics: '#preview-metrics', pause: '#pause', primary: '#journey-primary',
      feedback: '[data-reserved-region="surface-feedback"]', footer: '.onboarding-footer',
    };
    const boxes = Object.fromEntries(Object.entries(regions).map(([key, selector]) => {
      const element = document.querySelector(selector);
      return [key, element.getClientRects().length ? rect(element.getBoundingClientRect()) : null];
    }));
    const text = Object.fromEntries(Object.entries({
      title: regions.title, body: regions.body, badge: regions.badge, primary: regions.primary,
      footer: '.onboarding-footer > span, #privacy-link',
    }).map(([key, selector]) => [key, [...document.querySelectorAll(selector)].map(element => {
      const range = document.createRange();
      range.selectNodeContents(element);
      const fragments = [...range.getClientRects()].filter(box => box.width && box.height);
      const bound = element.getBoundingClientRect();
      const contained = fragments.every(fragment => {
        if (fragment.left < bound.left || fragment.right > bound.right
          || fragment.top < bound.top || fragment.bottom > bound.bottom) return false;
        for (let ancestor = element; ancestor; ancestor = ancestor.parentElement) {
          const { overflowX, overflowY } = getComputedStyle(ancestor);
          const clip = ancestor.getBoundingClientRect();
          if (['clip', 'hidden'].includes(overflowX) && (fragment.left < clip.left || fragment.right > clip.right)) return false;
          if (['clip', 'hidden'].includes(overflowY) && (fragment.top < clip.top || fragment.bottom > clip.bottom)) return false;
        }
        return true;
      });
      return { lines: new Set(fragments.map(({ y }) => y)).size, contained, fragments: fragments.map(rect) };
    })]));
    return { boxes, text, viewportHeight: innerHeight, viewportWidth: innerWidth, scrollWidth: document.documentElement.scrollWidth,
      scrollHeight: document.documentElement.scrollHeight, active: document.activeElement.id };
  });
}

export function assertPreviewLayout(ready, waiting, width, size) {
  const badgeDelta = waiting.boxes.badge.height - ready.boxes.badge.height;
  const narrow = width <= 390 && size === 32;
  for (const key of ['header', 'settings', 'icon', 'title', 'pause', 'primary']) {
    assert.deepEqual(waiting.boxes[key], ready.boxes[key], key);
  }
  for (const key of ['body', 'metrics']) {
    const { x, y, width, height } = ready.boxes[key];
    assert.deepEqual(waiting.boxes[key], { x, y: y + badgeDelta, width, height }, key);
  }
  for (const key of ['main', 'stage', 'card']) {
    const prior = ready.boxes[key];
    assert.deepEqual(waiting.boxes[key], { ...prior, height: prior.height + badgeDelta }, key);
  }
  assert.deepEqual(waiting.boxes.feedback, { ...ready.boxes.feedback, y: ready.boxes.feedback.y + badgeDelta }, 'Feedback anchor');
  const { x, width: footerWidth, height } = ready.boxes.footer;
  for (const snapshot of [ready, waiting]) {
    const { boxes, text, viewportHeight, viewportWidth, scrollHeight, scrollWidth } = snapshot;
    assert.deepEqual(boxes.footer, {
      x, y: Math.max(viewportHeight - height, boxes.main.y + boxes.main.height), width: footerWidth, height,
    }, 'Legal footer anchor');
    assert.equal(Math.round(boxes.footer.y + boxes.footer.height), scrollHeight, 'Reachable Legal footer');
    assert.equal(snapshot.active, 'journey-primary', 'Primary focus');
    assert(scrollWidth <= viewportWidth, 'Horizontal overflow');
    for (const name of ['title', 'body', 'badge', 'primary', 'footer']) {
      for (const entry of text[name]) assert(entry.lines > 0 && entry.contained, `${name} text is clipped or absent`);
    }
    if (width === 1440 && size === 16) {
      assert.equal(text.title[0].lines, 1, 'Title line budget');
      assert(text.body[0].lines <= 2, 'Body line budget');
      assert.equal(text.badge[0].lines, 1, 'Status line budget');
    }
  }
  if (!narrow) {
    assert.equal(badgeDelta, 0, 'Badge height');
  }
}
