import { ThemeProvider } from '@mui/material/styles';
import { cleanup, render } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';

import { MessageBubble } from '../src/components/inbox/MessageBubble';
import type { MessageView } from '../src/protocol';
import { theme } from '../src/theme';

function message(text: string, sentiment: MessageView['sentiment'] = 'neutral'): MessageView {
  return {
    message_id: 'message-1',
    text,
    sent_at: '2026-07-20T12:00:00Z',
    direction: 'inbound',
    sentiment,
  };
}

function renderBubble(text: string, sentiment?: MessageView['sentiment']) {
  return render(
    <ThemeProvider theme={theme} defaultMode="light">
      <ul>
        <MessageBubble message={message(text, sentiment)} />
      </ul>
    </ThemeProvider>,
  );
}

afterEach(() => cleanup());

describe('MessageBubble mark', () => {
  it('keeps the version notice with its message and outside the highlighted text', () => {
    const saved = message('First text');
    const { getByRole, getAllByRole } = render(<ThemeProvider theme={theme}><ul>
      <MessageBubble message={saved} />
      <MessageBubble message={{ ...saved, message_id: 'second', direction: 'outbound', stored_version_kept: true }}
        marked={{ messageId: 'second', words: 'text', span: { start: 6, end: 10 } }} />
    </ul></ThemeProvider>);
    const note = getByRole('note');
    const [, marked] = getAllByRole('article');
    expect(marked.contains(note)).toBe(true);
    expect(note.textContent).toBeTruthy();
    expect(marked.querySelector('p')?.textContent).toBe(saved.text);
    expect(marked.querySelector('mark')?.textContent).toBe('text');
  });

  const marked = (text: string, words: string, start = text.indexOf(words)) => {
    const { container, unmount } = render(<ThemeProvider theme={theme}><ul>
      <MessageBubble message={message(text)} marked={{ messageId: 'message-1', words, span: { start, end: start + words.length } }} />
    </ul></ThemeProvider>);
    const body = container.querySelector('p')!.innerHTML;
    unmount();
    return body;
  };

  it.each([
    ['plain text', 'Your garden, please', 'garden', 'Your <mark>garden</mark>, please'],
    ['formatted text', 'Your <b>big garden</b><br>please', 'garden', 'Your <b>big <mark>garden</mark></b><br>please'],
    ['an escaped character', 'Fish &amp; chips', 'chips', 'Fish &amp; <mark>chips</mark>'],
    ['words across a tag', 'big <b>gar</b>den', '<b>gar</b>den', 'big <b>gar</b>den'],
    ['words inside a tag', '<a href="https://garden.example">see</a>', 'garden', null],
    ['a message that has its own mark', '<mark>Your</mark> garden', 'garden', 'Your <mark>garden</mark>'],
  ])('marks the words in %s', (_case, text, words, body) => {
    const shown = marked(text, words);
    if (body === null) expect(shown).not.toMatch(/<mark>|[\u{E000}\u{E001}]/u);
    else expect(shown).toBe(body);
  });

  it.each([
    ['inside an escaped character', 'Fish &amp; chips', 'amp', 'Fish &amp; chips'],
    ['up to the last sign of an escaped character', 'Fish &amp; chips', 'Fish &amp', 'Fish &amp; chips'],
    ['inside the name of a tag', 'A <strong>big</strong> garden', 'strong', 'A <strong>big</strong> garden'],
    ['from the inside of a tag', 'A <b>big</b> garden', 'b>big', 'A <b>big</b> garden'],
    ['inside an attribute', '<span title="garden < yard > x">see</span>', 'garden', '<span title="garden < yard > x">see</span>'],
    ['across two tags', '<b>gar</b><i>den</i>', 'gar</b><i>den', '<b>gar</b><i>den</i>'],
    ['next to an escaped private character', '&#xE000;garden', 'garden', '\u{E000}garden'],
    ['next to a private character', '\u{E001}garden', 'garden', '\u{E001}garden'],
  ])('leaves the text as it was with words %s', (_case, text, words, body) => {
    expect(marked(text, words)).toBe(body);
  });

  it('lets no untrusted markup through with a mark', () => {
    expect(marked('<img src=x onerror=alert(1)>garden<script>alert(1)</script>', 'garden')).toBe('<mark>garden</mark>');
  });

  it('marks nothing when the message has other words in that place', () => {
    expect(marked('Your garden', 'garden', 3)).toBe('Your garden');
  });
});

describe('MessageBubble tone', () => {
  it('labels classified tone in words and omits neutral tone', () => {
    const positive = renderBubble('Thanks!', 'positive');
    expect(positive.container.querySelector('[role="article"]')?.textContent).toContain('Positive tone');
    positive.unmount();

    const neutral = renderBubble('Okay', 'neutral');
    expect(neutral.container.querySelector('[role="article"]')?.textContent).not.toContain('tone');
  });
});

describe('MessageBubble message HTML sanitization', () => {
  it('renders allowed formatting as real markup instead of literal tags', () => {
    const { container } = renderBubble(
      'Hello<br>World <a href="https://example.com/offer">the link</a>',
    );

    const article = container.querySelector('[role="article"]');
    expect(article?.querySelector('br')).toBeTruthy();

    const link = article?.querySelector('a');
    expect(link).toBeTruthy();
    expect(link?.getAttribute('href')).toBe('https://example.com/offer');
    expect(link?.getAttribute('target')).toBe('_blank');
    expect(link?.getAttribute('rel')).toBe('noopener noreferrer');

    expect(article?.textContent).not.toContain('<br>');
    expect(article?.textContent).not.toContain('<a ');
  });

  it('neutralizes script tags, event-handler attributes, and javascript: links', () => {
    const { container } = renderBubble(
      '<script>window.__pwned = true;</script>' +
        '<img src="x" onerror="window.__pwned = true">' +
        '<a href="javascript:window.__pwned=true" onclick="window.__pwned=true">click me</a>',
    );

    const article = container.querySelector('[role="article"]');
    expect(article?.querySelector('script')).toBeNull();
    expect(article?.querySelector('img')).toBeNull();
    expect(container.innerHTML).not.toContain('onerror');
    expect(container.innerHTML).not.toContain('onclick');
    expect(container.innerHTML).not.toContain('javascript:');

    const link = article?.querySelector('a');
    expect(link?.getAttribute('href')).toBeNull();
    expect(link?.textContent).toBe('click me');
  });
});
