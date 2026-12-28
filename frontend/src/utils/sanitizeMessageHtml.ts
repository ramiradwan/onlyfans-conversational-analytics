import DOMPurify from 'dompurify';

// Message bodies (OnlyFans platform content, relayed through Brain) carry inline
// HTML formatting — line breaks, links, bold/italic — but they are untrusted
// external input. Never render message text as HTML anywhere in the app without
// routing it through this allowlist first; a bare dangerouslySetInnerHTML of the
// raw text is an XSS vulnerability.
const ALLOWED_TAGS = ['br', 'a', 'b', 'strong', 'i', 'em', 'u', 's', 'p', 'span', 'ul', 'ol', 'li'];
const ALLOWED_ATTR = ['href', 'title'];
// Only http(s) and mailto links survive; javascript:, data:, and every other
// scheme are stripped from the href attribute entirely.
const ALLOWED_URI_REGEXP = /^(?:https?|mailto):/i;

// Every surviving link opens safely in a new tab, regardless of what attributes
// the sender's markup asked for.
DOMPurify.addHook('afterSanitizeAttributes', (node) => {
  if (node.tagName === 'A' && node.hasAttribute('href')) {
    node.setAttribute('target', '_blank');
    node.setAttribute('rel', 'noopener noreferrer');
  }
});

function sanitize(rawText: string): string {
  return DOMPurify.sanitize(rawText, {
    ALLOWED_TAGS,
    ALLOWED_ATTR,
    ALLOWED_URI_REGEXP,
    // Belt-and-suspenders: these are already excluded by the allowlists above,
    // but forbidding them explicitly documents the intent and survives a future
    // config change that loosens ALLOWED_TAGS/ALLOWED_ATTR by mistake.
    FORBID_TAGS: ['script', 'style', 'iframe', 'img', 'svg', 'object', 'embed'],
    FORBID_ATTR: ['style'],
  });
}

function parse(html: string): HTMLTemplateElement {
  const template = document.createElement('template');
  template.innerHTML = html;
  return template;
}

// Private-use characters stand for the ends of a phrase until the text around it is sanitized.
const PHRASE_ENDS = /[\u{E000}\u{E001}]/gu;
// Whole tags match first, so a phrase inside one is passed over.
const TAG_OR_PHRASE = /<(?:[^>"]|"[^"]*")*>|\u{E000}([^<]*)\u{E001}/gu;

/** With a phrase, its place in the text gets a mark element, unless that changes the text or crosses a tag. */
export function sanitizeMessageHtml(rawText: string, phrase?: { start: number; end: number } | null): string {
  const text = sanitize(rawText);
  if (!phrase) return text;
  const { start, end } = phrase;
  const marked = parse(sanitize(rawText.slice(0, start) + String.fromCodePoint(0xe000) + rawText.slice(start, end)
    + String.fromCodePoint(0xe001) + rawText.slice(end))).innerHTML;
  if (marked.replace(PHRASE_ENDS, '') !== parse(text).innerHTML) return text;
  return marked.replace(TAG_OR_PHRASE, (part, words?: string) => words === undefined ? part : `<mark>${words}</mark>`).replace(PHRASE_ENDS, '');
}

function previewContent(rawText: string, span?: { start: number; end: number }) {
  return parse(sanitizeMessageHtml(rawText, span).replace(/<\/?(?:br|p|ul|ol|li)\b[^>]*>/giu, ' ')).content;
}

// Keep plain text and the verified highlight. A preview button cannot contain another link.
export function markedPreview(rawText: string, span: { start: number; end: number }) {
  const content = previewContent(rawText, span);
  const mark = content.querySelector('mark');
  if (!mark) return { before: content.textContent, phrase: '', after: '' };
  const range = document.createRange();
  range.selectNodeContents(content);
  range.setEndBefore(mark);
  const before = range.toString();
  const phrase = mark.textContent;
  return { before, phrase, after: content.textContent.slice(before.length + phrase.length) };
}

export function messagePreview(rawText: string): string {
  const content = previewContent(rawText);
  return (content.textContent ?? '').replace(/\s+/gu, ' ').trim();
}
