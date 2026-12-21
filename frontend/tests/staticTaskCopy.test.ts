import { createHash } from 'node:crypto';
import fs from 'node:fs';
import ts from 'typescript';
import { describe, expect, it } from 'vitest';

const read = (file: string) => fs.readFileSync('../' + file, 'utf8').replace(/\r\n/g, '\n');
const parse = (file: string) => new DOMParser().parseFromString(read(file), 'text/html');
const baseline = JSON.parse(fs.readFileSync('tests/fixtures/protected-static-disclosures.json', 'utf8'));

function approvedSectionNames() {
  const source = read('extension/setup.html');
  return Object.entries(baseline.activation_sections).map(([name, digest]) => {
    const sections = [...source.matchAll(new RegExp(`data-approved-copy="${name}">\\n([\\s\\S]*?)</div>`, 'g'))];
    expect(sections, name).toHaveLength(1);
    expect(createHash('sha256').update(sections[0][1]).digest('hex'), name).toBe(digest);
    return name;
  });
}

describe('task-focused static copy', () => {
  it('keeps protected disclosures unchanged', () => {
    approvedSectionNames();
    const doc = parse('extension/setup.html');
    for (const [id, item] of Object.entries(baseline.blocks) as [string, { element_sha256: string }][]) {
      const element = doc.getElementById(id);
      expect(element, id).not.toBeNull();
      expect(createHash('sha256').update(element!.outerHTML).digest('hex'), id).toBe(item.element_sha256);
      if (id === 'pre-mode') {
        const review = element!.closest('#mode-choice');
        for (const mode of ['preview', 'full']) {
          expect(review?.querySelector(`#enable-${mode}`)?.hasAttribute('disabled')).toBe(true);
        }
        const announcements = ['terms-recorded', 'risk-recorded'];
        expect([...element!.querySelectorAll('input')].map(node => node.getAttribute('aria-describedby'))).toEqual(announcements);
        expect([...element!.querySelectorAll('[role="status"]')].map(node => node.id)).toEqual(announcements);
        const acknowledgements = read('extension/setup.html').match(/<label class="check-row">[\s\S]*?<\/label>/g);
        expect(acknowledgements).toHaveLength(2);
        expect([...element!.querySelectorAll('a')].map(node => node.getAttribute('href'))).toEqual([null, null]);
        const originalMarkup = acknowledgements!.join('').replace(/ aria-describedby="(?:terms|risk)-recorded"/g, '')
          .replace(/(<a id="(?:terms|risk)-link")>/g, '$1 href="#">');
        expect(createHash('sha256').update(originalMarkup).digest('hex')).toBe(baseline.acknowledgements_sha256);
        expect([...element!.children].map(node => node.id || node.querySelector('input')?.id)).toEqual([
          'terms-accepted', 'terms-recorded', 'risk-acknowledged', 'risk-recorded',
        ]);
      }
    }
  });
  it('keeps the release remedy outside the protected setup disclosures', () => {
    const doc = parse('extension/setup.html');
    const unavailable = doc.querySelector('#legal-unavailable');
    expect(unavailable?.querySelector('h2')?.textContent).toBe('Setup is unavailable in this version');
    expect(unavailable?.querySelector('p')?.textContent).toBe('Update the extension to continue.');
    expect(unavailable?.nextElementSibling?.id).toBe('mode-choice');
  });
  it('describes browser setup without naming the browser vendor', () => {
    const doc = parse('frontend/browser-tasks/index.html');
    expect(doc.title).not.toMatch(/\bChrome\b/u);
    expect(doc.querySelector('.setup-eyebrow')?.textContent).toBe('Browser setup');
  });
  it.each(['extension/setup.html', 'extension/options.html', 'frontend/onboarding/index.html', 'frontend/browser-tasks/index.html'])('has no semicolons in rendered copy in %s', (file) => {
    const doc = parse(file);
    doc.querySelectorAll('style,script').forEach((node) => node.remove());
    // Formatting rules cannot rewrite exact adopted text. Verify those bytes
    // before excluding only the three named sections from this copy-style rule.
    if (file === 'extension/setup.html') {
      for (const name of approvedSectionNames()) {
        const sections = doc.querySelectorAll(`[data-approved-copy="${name}"]`);
        expect(sections).toHaveLength(1);
        sections[0].remove();
      }
    }
    expect(doc.body.textContent).not.toContain(';');
  });
  it.each([
    'extension/setup.mts', 'extension/ui/setup-render.mts', 'extension/options.mts',
    'extension/runtime/customer-journey.mts', 'frontend/onboarding/view.js', 'frontend/browser-tasks/view.js',
  ])('has no semicolons in operational messages in %s', (file) => {
    const source = ts.createSourceFile(file, read(file), ts.ScriptTarget.Latest, true);
    const visit = (node: ts.Node) => {
      if (ts.isStringLiteralLike(node)) expect(node.text, file).not.toMatch(/[A-Za-z];\s/);
      ts.forEachChild(node, visit);
    };
    visit(source);
  });
  it('provides one setup instruction per task and keeps feedback empty until needed', () => {
    const doc = parse('frontend/onboarding/index.html');
    expect(doc.querySelector('#task-status')?.textContent).toBe('');
    expect(doc.querySelector('#task-title')?.textContent).toBe('Loading setup');
    expect(doc.querySelector('.setup-task-card')?.getAttribute('aria-busy')).toBe('true');
    expect(doc.querySelector('#task-description')?.textContent).toBe('');
    expect(doc.querySelector('.desktop-loading-action')?.getAttribute('aria-hidden')).toBe('true');
    expect(doc.querySelector('#recovery-options')).toBeNull();
    for (const control of doc.querySelectorAll('[aria-describedby]')) {
      for (const id of control.getAttribute('aria-describedby')!.split(' ')) expect(doc.getElementById(id), id).not.toBeNull();
    }
  });
});
