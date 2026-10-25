/** Split page text into plain and highlighted segments for a quote. */
export type TextSegment = { text: string; highlighted: boolean };

function escapeRegExp(value: string): string {
  return value.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

/**
 * Build a whitespace-tolerant pattern.
 *
 * Quotes are copied from PDF text and may contain line breaks or spacing that
 * the page text renders differently, so whitespace between quote words is
 * allowed to collapse to nothing.
 */
function quotePattern(quote: string): RegExp | null {
  const parts = quote
    .trim()
    .split(/\s+/)
    .filter((part) => part.length > 0)
    .map(escapeRegExp);
  if (parts.length === 0) return null;
  return new RegExp(parts.join("\\s*"), "gi");
}

/** Mark every occurrence of `quote` inside `text`; returns the untouched text when absent. */
export function highlightQuote(text: string, quote?: string | null): TextSegment[] {
  if (text.length === 0) return [];

  const pattern = quotePattern(quote ?? "");
  if (!pattern) return [{ text, highlighted: false }];

  const segments: TextSegment[] = [];
  let cursor = 0;

  for (const match of text.matchAll(pattern)) {
    const start = match.index ?? 0;
    if (start > cursor) segments.push({ text: text.slice(cursor, start), highlighted: false });
    segments.push({ text: match[0], highlighted: true });
    cursor = start + match[0].length;
  }

  if (segments.length === 0) return [{ text, highlighted: false }];
  if (cursor < text.length) segments.push({ text: text.slice(cursor), highlighted: false });
  return segments;
}
