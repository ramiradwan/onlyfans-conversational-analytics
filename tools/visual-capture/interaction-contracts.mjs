import { contrastAgainst, inks, photograph } from './appearance-contracts.mjs';

/**
 * Whatever a click acts on, found by its tag or its role. A field with a list, a select or a combobox, isn't here:
 * it opens on the press of the mouse, not on the click, and its list would lie over the controls after it.
 */
const ROLES = ['button', 'link', 'tab', 'option', 'menuitem', 'menuitemcheckbox', 'menuitemradio', 'checkbox', 'radio', 'switch'];
const CLICKABLE = `a[href], button, summary, input:is([type="checkbox"], [type="radio"], [type="button"], [type="submit"]), ${
  ROLES.map(role => `[role="${role}"]:not(input)`).join(', ')}`;
const CHOSEN = '[aria-selected="true"], [aria-pressed="true"], [aria-checked="true"], [aria-current]:not([aria-current="false"]), :checked';

/** Room for the ring around a control and a strip of what it stands on. */
const MARGIN = 6;

/**
 * Marks one of each look that no page had before. Two things look alike when the same rules apply to them,
 * they stand on the same colour, the same inks are in them and the same sides have room for the ring.
 * A look beside another chosen one is marked once more, together with that one. A control that people see
 * but can't reach is a fault, so that no page passes because nothing on it was looked at.
 */
async function markNewLooks(page, seen) {
  const { found, covered } = await page.evaluate(({ CLICKABLE, CHOSEN, MARGIN }) => {
    const parts = [], nodes = [], covered = [];
    for (const [index, node] of document.querySelectorAll(CLICKABLE).entries()) {
      // It isn't shown, it does nothing for now, or it is behind an open dialog.
      if (!node.checkVisibility({ visibilityProperty: true }) || node.matches(':disabled, [aria-disabled="true"]') || node.closest('[inert], [aria-hidden="true"]')
        || document.querySelector('dialog:modal')?.contains(node) === false) continue;
      // This pointer says that there is something to read, not to click.
      if (getComputedStyle(node).cursor === 'help') continue;
      // The input of a checkbox or a switch is transparent, and people see what surrounds it.
      let control = node;
      while (node instanceof HTMLInputElement && ['0', 'absolute'].some(value => [getComputedStyle(control).opacity, getComputedStyle(control).position].includes(value))) control = control.parentElement;
      control.scrollIntoView({ block: 'center', inline: 'center', behavior: 'instant' });
      const { left, top, right, bottom, width } = control.getBoundingClientRect();
      // Only a screen reader finds it.
      if (width <= 1) continue;
      // The middle of a link that wraps can lie between its lines, so the widest line counts. Its box is as wide as the paragraph, so its size is that of its lines.
      const lines = [...control.getClientRects()], line = lines.reduce((widest, box) => box.width > widest.width ? box : widest);
      const size = lines.reduce((sum, box) => sum + box.width * box.height, 0);
      // A parent that it fills belongs to it, with the words that lie over it there.
      const filled = (box) => Math.max(...[left - box.left, top - box.top, right - box.right, bottom - box.bottom].map(Math.abs)) < 0.5;
      while (filled(control.parentElement.getBoundingClientRect())) control = control.parentElement;
      const name = node.ariaLabel || node.textContent.trim().slice(0, 40) || node.id || node.tagName.toLowerCase();
      const over = document.elementFromPoint(line.x + line.width / 2, line.y + line.height / 2);
      if (!control.contains(over)) {
        covered.push(`“${name}” can't be reached: ${over ? `<${over.tagName.toLowerCase()} class="${over.getAttribute('class') ?? ''}"> lies over it` : 'its middle is out of view'}`);
        continue;
      }
      const look = (item) => {
        const { color, backgroundColor, backgroundImage, border, boxShadow } = getComputedStyle(item);
        return [color, backgroundColor, backgroundImage, border, boxShadow].join();
      };
      const cut = [false, false, false, false];
      for (let area = control.parentElement; area; area = area.parentElement) {
        if (getComputedStyle(area).overflow === 'visible') continue;
        const edge = area.getBoundingClientRect();
        [left - edge.left, top - edge.top, edge.right - right, edge.bottom - bottom].forEach((room, side) => { cut[side] ||= room < MARGIN; });
      }
      let ground = control.parentElement;
      while (ground.parentElement && getComputedStyle(ground).backgroundColor.match(/^rgba\(.*, 0\)$|\/ 0\)$/u)) ground = ground.parentElement;
      node.dataset.clickable = control.dataset.control = index;
      nodes.push(node);
      parts.push({ index, chosen: node.matches(CHOSEN), name, size, line: { x: line.x - left, y: line.y - top, width: line.width, height: line.height },
        looks: [[node.tagName, node.className, node.matches(CHOSEN), getComputedStyle(ground).backgroundColor, cut,
          ...new Set([control, ...control.querySelectorAll('*')].map(look))].join('|')] });
    }
    // Controls of one kind belong together when the same parent is the nearest one that holds another of them.
    const kind = nodes.map(node => node.tagName + node.role);
    const groups = nodes.map((node, i) => {
      let group = node.parentElement;
      while (group && !nodes.some((other, j) => other !== node && kind[j] === kind[i] && group.contains(other))) group = group.parentElement;
      return group;
    });
    parts.forEach((part, i) => {
      const beside = !part.chosen && parts.find(({ chosen }, j) => chosen && kind[j] === kind[i] && groups[j] === groups[i]);
      if (!beside) return;
      part.beside = beside.index;
      part.looks.push(part.looks[0] + ' beside ' + beside.looks[0]);
    });
    return { found: parts, covered };
  }, { CLICKABLE, CHOSEN, MARGIN });
  const added = found.filter(({ looks }) => looks.filter(look => !seen.has(look) && seen.add(look)).length);
  return { controls: found.length, covered, parts: found.filter(part => added.includes(part) || added.some(({ beside }) => beside === part.index)) };
}

/** What the pictures of a control show: at rest, focused, pointed at and pressed. */
async function compare(page, clip, box, line, pictures) {
  return page.evaluate(async ({ clip, box, line, pictures }) => {
    const pixels = async (picture) => {
      const image = new Image();
      image.src = 'data:image/png;base64,' + picture;
      await image.decode();
      const screen = Object.assign(document.createElement('canvas'), { width: image.width, height: image.height }).getContext('2d', { willReadFrequently: true });
      screen.drawImage(image, 0, 0);
      return screen.getImageData(0, 0, image.width, image.height).data;
    };
    const all = await Promise.all(pictures.map(pixels)), [rest, , pointed, pressed] = all;
    const within = (reach) => (i) => {
      const x = i % clip.width + clip.x, y = Math.floor(i / clip.width) + clip.y;
      return x >= box.x - reach && x < box.x + box.width + reach && y >= box.y - reach && y < box.y + box.height + reach;
    };
    const inside = within(0), near = within(2);
    /** Words and icons cover less than half of a control, and a tint is dithered, so the middle value is the fill. */
    const middle = (data, wanted) => [0, 1, 2].map((channel) => {
      const values = [];
      for (let i = 0; i < data.length / 4; i++) if (wanted(i)) values.push(data[i * 4 + channel]);
      return values.sort((a, b) => a - b)[values.length >> 1];
    });
    const linear = Array.from({ length: 256 }, (_, i) => i / 255 <= 0.04045 ? i / 255 / 12.92 : ((i / 255 + 0.055) / 1.055) ** 2.4);
    const light = (data, i) => 0.2126 * linear[data[i * 4]] + 0.7152 * linear[data[i * 4 + 1]] + 0.0722 * linear[data[i * 4 + 2]] + 0.05;
    const contrast = (data, other, i) => Math.max(light(data, i) / light(other, i), light(other, i) / light(data, i));
    /** How many pixels have at least this contrast with the same pixel of the other picture. */
    const differ = (data, other, least) => {
      let count = 0;
      for (let i = 0; i < data.length / 4; i++) if (contrast(data, other, i) >= least) count++;
      return count;
    };
    /** The sides on which most lines out of the middle of the control cross the ring. A letter beside it may lie under some of them. */
    const middleX = Math.round(line.x + line.width / 2) - clip.x, middleY = Math.round(line.y + line.height / 2) - clip.y;
    const sides = { left: [-1, 0], right: [1, 0], top: [0, -1], bottom: [0, 1] };
    const ring = Object.keys(sides).filter((side) => {
      const [stepX, stepY] = sides[side], reach = Math.floor((stepX ? line.height : line.width) / 4);
      let crossed = 0;
      for (let aside = -reach; aside <= reach; aside++) {
        for (let x = middleX + (stepX ? 0 : aside), y = middleY + (stepX ? aside : 0); x >= 0 && x < clip.width && y >= 0 && y < clip.height; x += stepX, y += stepY) {
          if (contrast(all[1], rest, y * clip.width + x) >= 3) { crossed++; break; }
        }
      }
      return crossed > reach;
    });
    return { ground: middle(rest, i => near(i) && !inside(i)), fills: all.map(data => middle(data, inside)),
      ring, hover: differ(pointed, rest, 1.1), press: differ(pressed, pointed, 1.03) };
  }, { clip, box, line, pictures });
}

/** The way from one colour to another in OKLab, in hundredths: lightness first, then hue on two axes. */
function way(from, to) {
  const [start, end] = [from, to].map((color) => {
    const [r, g, b] = color.map(value => value / 255).map(value => value <= 0.04045 ? value / 12.92 : ((value + 0.055) / 1.055) ** 2.4);
    const [l, m, s] = [0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b, 0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b,
      0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b].map(Math.cbrt);
    return [0.2104542553 * l + 0.7936177850 * m - 0.0040720468 * s, 1.9779984951 * l - 2.4285922050 * m + 0.4505937099 * s,
      0.0259040371 * l + 0.7827717662 * m - 0.8086757660 * s];
  });
  return end.map((value, i) => 100 * (value - start[i]));
}

/** A person sees a distance of about 2. */
export const distance = (a, b) => Math.hypot(...way(a, b));

/**
 * Whether a fill is at least as far from the ground as the chosen one, on the same way. A chosen fill of another hue
 * is a sign of its own, however pale: the palest jade differs from the greys by 1.1, and they among themselves by 0.5.
 */
function overtakes(fill, { ground, rest }) {
  const chosen = way(ground, rest.fill), reach = Math.hypot(...chosen), [, ...hue] = way(fill, rest.fill);
  // A tab or a checkbox is chosen by a line or a mark, and its fill is the ground.
  if (reach < 1 || Math.hypot(...hue) > 0.75) return false;
  return way(ground, fill).reduce((sum, value, i) => sum + value * chosen[i] / reach, 0) >= reach;
}

/** Points at, presses and focuses one of each new look on the page as it stands. Nothing is clicked. */
export async function inspectInteractions(page, seen = new Set()) {
  await page.mouse.move(0, 0);
  // A tooltip may lie over a neighbour.
  await page.addStyleTag({ content: '[role="tooltip"] { visibility: hidden !important; }' });
  const { controls, covered, parts } = await markNewLooks(page, seen);
  for (const part of parts) part.beside = parts.find(({ index }) => index === part.beside);
  // At the edge of a scroll area, the area would cut off the ring.
  const show = ({ index }) => page.locator(`[data-control="${index}"]`).evaluate(node => node.scrollIntoView({ block: 'center', inline: 'center', behavior: 'instant' }));
  const see = async ({ index }) => {
    const control = page.locator(`[data-control="${index}"]`), { clip, picture } = await photograph(control, MARGIN);
    const { box, sign } = await control.evaluate(node => {
      const { x, y, width, height } = node.getBoundingClientRect(), { borderWidth, borderColor, boxShadow, fontWeight } = getComputedStyle(node);
      return { box: { x, y, width, height }, sign: [borderWidth === '0px' || borderColor, boxShadow, fontWeight, getComputedStyle(node, '::before').background, getComputedStyle(node, '::after').background] };
    });
    return { clip, picture, box, sign, inks: await inks(control, { clip, picture }) };
  };
  await page.evaluate(() => {
    document.activeElement?.blur();
    // Going down and up on the same thing would be a click.
    addEventListener('click', event => { event.preventDefault(); event.stopImmediatePropagation(); }, true);
  });
  for (const part of parts) {
    await show(part);
    part.rest = await see(part);
  }
  for (const part of parts) {
    await show(part);
    // A key makes the next focus one of the keyboard.
    await page.keyboard.press('ArrowLeft');
    await page.locator(`[data-clickable="${part.index}"]`).focus();
    part.focused = await see(part);
    await page.evaluate(() => document.activeElement.blur());
  }
  for (const part of parts) {
    const { box } = part.rest, line = { ...part.line, x: box.x + part.line.x, y: box.y + part.line.y };
    await show(part);
    await page.mouse.move(line.x + line.width / 2, line.y + line.height / 2);
    part.pointed = await see(part);
    await page.mouse.down();
    part.pressed = await see(part);
    await page.mouse.up();
    await page.mouse.move(0, 0);
    const states = [part.rest, part.focused, part.pointed, part.pressed];
    const { fills, ...shown } = await compare(page, part.rest.clip, box, line, states.map(({ picture }) => picture));
    states.forEach((state, i) => { state.fill = fills[i]; });
    Object.assign(part, shown);
  }
  return { controls, parts, faults: [...covered, ...parts.flatMap(interactionFaults)] };
}

/** What is wrong with a control in one of its states, in words. */
function interactionFaults({ name, chosen, beside, size, ground, ring, hover, press, rest, focused, pointed, pressed }) {
  const faults = [], fault = (text) => faults.push(`“${name}” ${text}`);
  for (const [when, state] of Object.entries({ 'at rest': rest, 'focused': focused, 'pointed at': pointed, 'pressed': pressed })) {
    for (const { text, icon, ink, backdrop } of state.inks) {
      const contrast = contrastAgainst(ink, backdrop), least = icon ? 3 : 4.5;
      if (contrast < least) fault(`${when}: “${text.trim()}” has a contrast of ${contrast.toFixed(2)}:1, below ${least}:1`);
    }
  }
  const visible = size / 100;
  if (hover < visible) fault('shows nothing when pointed at');
  if (press < visible) fault('looks the same pressed as pointed at');
  if (['x', 'y', 'width', 'height'].some(side => Math.abs(pointed.box[side] - rest.box[side]) > 0.01)) fault('moves when pointed at');
  if (ring.length < 4) fault(`has no clear ring for the keyboard${ring.length ? `, only its ${ring.join(' and ')}` : ''}`);
  if (chosen && (distance(pointed.fill, ground) < distance(rest.fill, ground) || pointed.sign.join() !== rest.sign.join())) fault('looks less chosen when pointed at');
  for (const [when, state] of Object.entries({ 'pointed at': pointed, pressed })) {
    if (beside && overtakes(state.fill, beside)) fault(`looks more chosen than “${beside.name}” when ${when}`);
  }
  return faults;
}

/** Fails when a control on the page looks wrong in one of its states. Leaves the page unusable, so it comes last. Says how many it looked at. */
export async function assertInteractions(page, seen) {
  const { controls, parts, faults } = await inspectInteractions(page, seen);
  if (faults.length) throw new Error(faults.join('\n'));
  return { controls, looks: parts.length };
}
