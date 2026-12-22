import React from 'react';

const DIGITS_ONLY_RE = /^\d+$/;
const DIGIT_CHAR_RE = /\d/;
const FORMATTED_PHONE_SEP_RE = /[-()+\s]/;

export type HighlightRange = readonly [number, number];

function extractDigitsWithIndices(text: string): { digits: string; indices: number[] } {
  let digits = '';
  const indices: number[] = [];
  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i];
    if (DIGIT_CHAR_RE.test(ch)) {
      digits += ch;
      indices.push(i);
    }
  }
  return { digits, indices };
}

function findLiteralRanges(text: string, trimmedQuery: string): HighlightRange[] {
  const lowerText = text.toLowerCase();
  const lowerQuery = trimmedQuery.toLowerCase();
  const step = lowerQuery.length;
  if (step === 0) return [];

  const ranges: HighlightRange[] = [];
  let pos = 0;
  while (pos <= lowerText.length - step) {
    const idx = lowerText.indexOf(lowerQuery, pos);
    if (idx === -1) break;
    ranges.push([idx, idx + step]);
    pos = idx + step;
  }
  return ranges;
}

/**
 * Find all non-overlapping character ranges in `text` matching `query` (exact case-insensitive
 * substring, with separator-aware fallback for formatted phone numbers like `123-45-67` or `+7 (495)`).
 */
export function findHighlightRanges(text: string, query: string): HighlightRange[] {
  const trimmed = query.trim();
  if (!text || !trimmed) return [];

  const literal = findLiteralRanges(text, trimmed);
  if (literal.length > 0) return literal;

  if (DIGITS_ONLY_RE.test(trimmed) && FORMATTED_PHONE_SEP_RE.test(text)) {
    const { digits, indices } = extractDigitsWithIndices(text);
    const digitMatches = findLiteralRanges(digits, trimmed);
    if (digitMatches.length > 0) {
      return digitMatches.map(([dStart, dEnd]) => [indices[dStart], indices[dEnd - 1] + 1]);
    }
  }

  return [];
}

/**
 * Highlight matches that span across split `abc` (`+7 (495)`) and `local_number` (`123-45-67`)
 * cells when the user searches a contiguous digit sequence such as `4951234` or `74951234567`.
 */
export function findSplitPhoneHighlightRanges(
  text: string,
  query: string,
  part: 'abc' | 'local',
  siblingText: string,
): HighlightRange[] {
  const direct = findHighlightRanges(text, query);
  if (direct.length > 0) return direct;

  const trimmed = query.trim();
  if (!text || !siblingText || !DIGITS_ONLY_RE.test(trimmed)) return [];

  const abcInfo =
    part === 'abc' ? extractDigitsWithIndices(text) : extractDigitsWithIndices(siblingText);
  const localInfo =
    part === 'local' ? extractDigitsWithIndices(text) : extractDigitsWithIndices(siblingText);

  const combinedDigits = abcInfo.digits + localInfo.digits;
  const combinedMatches = findLiteralRanges(combinedDigits, trimmed);
  if (combinedMatches.length === 0) return [];

  const abcLen = abcInfo.digits.length;
  const sliceStart = part === 'abc' ? 0 : abcLen;
  const sliceEnd = part === 'abc' ? abcLen : combinedDigits.length;
  const partIndices = part === 'abc' ? abcInfo.indices : localInfo.indices;

  const ranges: HighlightRange[] = [];
  for (const [mStart, mEnd] of combinedMatches) {
    const ovStart = Math.max(mStart, sliceStart);
    const ovEnd = Math.min(mEnd, sliceEnd);
    if (ovStart < ovEnd) {
      const localStart = ovStart - sliceStart;
      const localEnd = ovEnd - sliceStart;
      ranges.push([partIndices[localStart], partIndices[localEnd - 1] + 1]);
    }
  }
  return ranges;
}

export function renderHighlightedText(
  text: string,
  ranges: ReadonlyArray<HighlightRange>,
): React.ReactNode {
  if (!text || ranges.length === 0) return text;

  const nodes: React.ReactNode[] = [];
  let cursor = 0;
  for (let i = 0; i < ranges.length; i += 1) {
    const [start, end] = ranges[i];
    if (start > cursor) {
      nodes.push(text.slice(cursor, start));
    }
    nodes.push(
      <mark key={`${start}-${end}`} className="oss-search-mark">
        {text.slice(start, end)}
      </mark>,
    );
    cursor = end;
  }
  if (cursor < text.length) {
    nodes.push(text.slice(cursor));
  }
  return nodes;
}
