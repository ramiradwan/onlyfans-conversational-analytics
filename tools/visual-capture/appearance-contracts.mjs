export function contrastAgainst(foreground, backdrop) {
  const rgb = foreground.slice(0, 3).map((c, i) => (c * foreground[3] + backdrop[i] * (1 - foreground[3])) / 255);
  const luminance = (channels) => channels.map((c) => c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4)
    .reduce((sum, c, i) => sum + c * [0.2126, 0.7152, 0.0722][i], 0);
  const a = luminance(rgb), b = luminance(backdrop.slice(0, 3).map((c) => c / 255));
  return (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
}

/** A part of the page as it stands on the screen, with a margin around it. */
export async function photograph(part, margin = 0) {
  await part.scrollIntoViewIfNeeded();
  const clip = await part.evaluate((node, margin) => {
    const { left, top, right, bottom } = node.getBoundingClientRect();
    const x = Math.max(0, Math.floor(left) - margin), y = Math.max(0, Math.floor(top) - margin);
    return { x, y, width: Math.min(innerWidth, Math.ceil(right) + margin) - x, height: Math.min(innerHeight, Math.ceil(bottom) + margin) - y };
  }, margin);
  return { clip, picture: (await part.page().screenshot({ clip, scale: 'css', animations: 'disabled' })).toString('base64') };
}

/** Every text and icon in a part of the page, with its colour and the one a picture shows behind it. */
export async function inks(part, { clip, picture }) {
  return part.evaluate(async (node, { clip, picture }) => {
    const image = new Image();
    image.src = 'data:image/png;base64,' + picture;
    await image.decode();
    const canvas = (width, height) => Object.assign(document.createElement('canvas'), { width, height }).getContext('2d', { willReadFrequently: true });
    const screen = canvas(image.width, image.height), paint = canvas(1, 1);
    screen.drawImage(image, 0, 0);
    /** Letters cover less than half of their line, so the most frequent colour there is the one behind them. An icon can cover more. */
    const behind = ({ x, y, width, height }, ink) => {
      const { data } = screen.getImageData(x - clip.x, y - clip.y, width, height);
      const colors = new Map();
      for (let i = 0; i < data.length; i += 4) {
        if (ink.slice(0, 3).every((channel, c) => Math.abs(channel - data[i + c]) <= 2)) continue;
        const color = data.slice(i, i + 4).join();
        colors.set(color, (colors.get(color) ?? 0) + 1);
      }
      return [...colors].reduce((most, color) => color[1] > most[1] ? color : most, [ink.join(), 0])[0].split(',').map(Number);
    };
    const ink = (item) => {
      paint.clearRect(0, 0, 1, 1);
      paint.fillStyle = getComputedStyle(item).color;
      paint.fillRect(0, 0, 1, 1);
      return [...paint.getImageData(0, 0, 1, 1).data].map((channel, i) => i === 3 ? channel / 255 : channel);
    };
    const nodes = document.createTreeWalker(node, NodeFilter.SHOW_ALL), found = [];
    while (nodes.nextNode()) {
      const item = nodes.currentNode, icon = item instanceof SVGSVGElement, owner = icon ? item : item.parentElement;
      // What is only heard is one pixel wide or cut away.
      if (!icon && !(item instanceof Text && item.data.trim()) || owner.getBoundingClientRect().width <= 1 || getComputedStyle(owner).clipPath !== 'none') continue;
      const range = document.createRange();
      range.selectNode(item);
      const line = [...range.getClientRects()].reduce((most, box) => box.width > most.width ? box : most);
      const color = ink(owner);
      found.push({ text: icon ? 'icon' : item.data, icon, ink: color, backdrop: behind(line, color) });
    }
    return found;
  }, { clip, picture });
}

const months = 'Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sept?|Oct|Nov|Dec';
const dates = `\\b(?:today|yesterday|\\d{1,2}:\\d{2}|\\d{1,2} (?:${months})(?: \\d{4})?)\\b|\\d[\\d.,]*`;

/** The words of the interface that stand more than once in a part of the page. Its data doesn't count: the given names and messages, dates and numbers. */
export async function repeatedWords(part, data) {
  const texts = await part.evaluate((node) => {
    const lines = new Map();
    const texts = document.createTreeWalker(node, NodeFilter.SHOW_TEXT);
    while (texts.nextNode()) {
      const { data, parentElement: parent } = texts.currentNode;
      // What is only heard is one pixel wide.
      if (parent.getBoundingClientRect().width <= 1 || !parent.checkVisibility({ opacityProperty: true, visibilityProperty: true })) continue;
      // A name or a marked phrase inside a line belongs to it.
      let line = parent;
      for (let item = parent; item !== node; item = item.parentElement) {
        if ([...item.childNodes].some(child => child.nodeType === Node.TEXT_NODE && child.data.trim())) line = item;
      }
      lines.set(line, (lines.get(line) ?? '') + data);
    }
    return [...lines.values()];
  });
  const known = [...data].sort((a, b) => b.length - a.length).map(value => value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'));
  const words = texts.flatMap(text => text.split(new RegExp([...known, dates].join('|'), 'gi')))
    .map(piece => piece.toLowerCase().replace(/^\P{L}+|\P{L}+$/gu, '')).filter(Boolean);
  return [...new Set(words)].map(word => [word, words.filter(other => other === word).length]).filter(([, times]) => times > 1);
}

/** Browser checks for local font loading, numeric hierarchy and text containment. */
export async function assertNumericTypography(page, viewport) {
  await page.evaluate((width) => {
    const metrics = [...document.querySelectorAll('.MuiTypography-kpi, .MuiTypography-metric, .MuiTypography-insight, [data-visual="reply-metric-value"]')];
    if (metrics.length === 0) return;
    const loaded = [...document.fonts].some((face) => face.family.includes('Space Grotesk Variable') && face.status === 'loaded');
    if (!loaded) throw new Error('The bundled numeric font did not load');
    for (const value of metrics) {
      const family = getComputedStyle(value).fontFamily.split(',')[0].replaceAll('"', '').trim();
      if (family !== 'Space Grotesk Variable') throw new Error('Numeric role lost its display font');
      if (value.clientWidth && value.scrollWidth > value.clientWidth + 1) throw new Error('Numeric value is clipped');
    }
    for (const heading of document.querySelectorAll('h1,h2,h3')) {
      if (!heading.matches('main[data-journey-state="desktop.passkey_sign_in"] h1.MuiTypography-passkeyTitle') && getComputedStyle(heading).fontFamily.includes('Space Grotesk')) throw new Error('Display font leaked into a heading');
    }
    const total = document.querySelector('[data-visual="conversation-total"]');
    const messages = document.querySelector('[data-visual="message-total"]');
    if (!total || !messages) return;
    if (parseFloat(getComputedStyle(total).fontSize) < parseFloat(getComputedStyle(messages).fontSize) * 1.5) {
      throw new Error('Dashboard lost its dominant total');
    }
    if (width < 900) return;
    const baseline = (element) => {
      const marker = document.createElement('span');
      marker.style.cssText = 'display:inline-block;width:0;height:0;padding:0;margin:0';
      (element.querySelector('[data-region-content]') ?? element).appendChild(marker);
      const y = marker.getBoundingClientRect().top;
      marker.remove();
      return y;
    };
    if (Math.abs(baseline(total) - baseline(messages)) > 1) throw new Error('Dashboard number baselines diverged');
  }, viewport.width);
}
