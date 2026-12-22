import React from 'react';
import { describe, expect, it } from 'vitest';
import {
  findHighlightRanges,
  findSplitPhoneHighlightRanges,
  renderHighlightedText,
} from '../utils/highlightSearch';

describe('highlightSearch utilities', () => {
  it('finds all non-overlapping literal case-insensitive matches', () => {
    expect(findHighlightRanges('79139001122', '913')).toEqual([[1, 4]]);
    expect(findHighlightRanges('7770077', '77')).toEqual([
      [0, 2],
      [5, 7],
    ]);
    expect(findHighlightRanges('Alpha.PBX.com', 'alpha.pbx')).toEqual([[0, 9]]);
    expect(findHighlightRanges('192.0.2.10:5060', '192.0.2')).toEqual([[0, 7]]);
    expect(findHighlightRanges('AAA-BB-CC', 'bb-cc')).toEqual([[4, 9]]);
  });

  it('does not normalize digits (e.g. 8 vs 7 stays literal)', () => {
    expect(findHighlightRanges('79139001122', '8913')).toEqual([]);
    expect(findHighlightRanges('79139001122', '+7 (913)')).toEqual([]);
  });

  it('handles empty inputs and regex metacharacters safely', () => {
    expect(findHighlightRanges('', '495')).toEqual([]);
    expect(findHighlightRanges('74951234567', '')).toEqual([]);
    expect(findHighlightRanges('74951234567', '   ')).toEqual([]);
    expect(findHighlightRanges('10.20.30.40', '10.20')).toEqual([[0, 5]]);
    expect(findHighlightRanges('10x20.30.40', '10.20')).toEqual([]);
    expect(findHighlightRanges('+7 (495)', '(495)')).toEqual([[3, 8]]);
  });

  it('matches contiguous digit sequences inside formatted phone cells', () => {
    expect(findHighlightRanges('123-45-67', '456')).toEqual([[4, 8]]);
    expect(findHighlightRanges('123-45-67', '1234567')).toEqual([[0, 9]]);
    expect(findHighlightRanges('+7 (495)', '7495')).toEqual([[1, 7]]);
    expect(findHighlightRanges('+7 (495)', '495')).toEqual([[4, 7]]);
  });

  it('highlights matches spanning across split abc and local_number cells', () => {
    // Query "4951234" spans "+7 (495)" + "123-45-67"
    expect(findSplitPhoneHighlightRanges('+7 (495)', '4951234', 'abc', '123-45-67')).toEqual([
      [4, 7],
    ]);
    expect(findSplitPhoneHighlightRanges('123-45-67', '4951234', 'local', '+7 (495)')).toEqual([
      [0, 5],
    ]);

    // Full 11-digit query "74951234567" highlights both parts cleanly
    expect(findSplitPhoneHighlightRanges('+7 (495)', '74951234567', 'abc', '123-45-67')).toEqual([
      [1, 7],
    ]);
    expect(findSplitPhoneHighlightRanges('123-45-67', '74951234567', 'local', '+7 (495)')).toEqual([
      [0, 9],
    ]);

    // Single-part match only highlights the matching cell
    expect(findSplitPhoneHighlightRanges('+7 (495)', '456', 'abc', '123-45-67')).toEqual([]);
    expect(findSplitPhoneHighlightRanges('123-45-67', '456', 'local', '+7 (495)')).toEqual([
      [4, 8],
    ]);
  });

  it('renders plain text when no ranges match and <mark class="oss-search-mark"> fragments otherwise', () => {
    expect(renderHighlightedText('79139001122', [])).toBe('79139001122');

    const rendered = renderHighlightedText('79139001122', [[1, 4]]);
    expect(Array.isArray(rendered)).toBe(true);
    const parts = rendered as React.ReactNode[];
    expect(parts).toHaveLength(3);
    expect(parts[0]).toBe('7');
    expect(React.isValidElement(parts[1])).toBe(true);
    const markEl = parts[1] as React.ReactElement<{ className?: string; children?: string }>;
    expect(markEl.type).toBe('mark');
    expect(markEl.props.className).toBe('oss-search-mark');
    expect(markEl.props.children).toBe('913');
    expect(parts[2]).toBe('9001122');
  });
});
