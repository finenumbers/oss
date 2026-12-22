import { describe, expect, it } from 'vitest';
import {
  TABLE_ROW_HEIGHT,
  VIRTUALIZE_MIN_ROWS,
  computeVirtualRange,
} from '../components/DataTable';
import { formatIsoDateTimeToRu, formatIsoDateToRu } from '../utils/dateFormat';
import { formatDecimal2 } from '../utils/numberFormat';

describe('Stage 5 date, number, and 20px row-height invariants', () => {
  it('formats ISO dates and datetimes strictly verbatim as DD.MM.YYYY without timezone shift', () => {
    // Naive local SMG timestamp (must never shift across timezone boundaries)
    expect(formatIsoDateTimeToRu('2026-12-22T23:59:59')).toBe('22.12.2026 23:59:59');
    expect(formatIsoDateTimeToRu('2026-01-01 00:00:05')).toBe('01.01.2026 00:00:05');
    // Strict UTC RTU timestamp with Z / +00:00 offset
    expect(formatIsoDateTimeToRu('2026-12-22T00:01:02Z')).toBe('22.12.2026 00:01:02');
    expect(formatIsoDateTimeToRu('2026-12-22T07:30:50.123456+00:00')).toBe('22.12.2026 07:30:50');
    // Date-only fallback & passthrough for non-ISO strings
    expect(formatIsoDateTimeToRu('2026-12-22')).toBe('22.12.2026');
    expect(formatIsoDateTimeToRu('invalid')).toBe('invalid');
    expect(formatIsoDateToRu('2026-03-09')).toBe('09.03.2026');
    expect(formatIsoDateToRu('  2026-12-31T12:00:00Z  ')).toBe('31.12.2026');
    expect(formatIsoDateToRu('already 09.03.2026')).toBe('already 09.03.2026');
  });

  it('formats decimal_2 values across string inputs, negative values, and non-finite guards', () => {
    expect(formatDecimal2(null)).toBe('');
    expect(formatDecimal2(undefined)).toBe('');
    expect(formatDecimal2(' 1 250,5 ')).toBe('1 250.50');
    expect(formatDecimal2(-42.5)).toBe('-42.50');
    expect(formatDecimal2(-0.004)).toBe('0.00');
    expect(formatDecimal2(Number.NaN)).toBe('NaN');
    expect(formatDecimal2(Number.POSITIVE_INFINITY)).toBe('Infinity');
  });

  it('preserves strict 20px row height geometry in DataTable virtualization', () => {
    expect(TABLE_ROW_HEIGHT).toBe(20);

    const small = computeVirtualRange({
      totalRows: VIRTUALIZE_MIN_ROWS - 1,
      scrollTop: 0,
      viewportHeight: 600,
    });
    expect(small.virtualized).toBe(false);
    expect(small.startIndex).toBe(0);
    expect(small.endIndex).toBe(VIRTUALIZE_MIN_ROWS - 1);

    const totalRows = 5000;
    const mid = computeVirtualRange({
      totalRows,
      scrollTop: 25000,
      viewportHeight: 600,
    });
    expect(mid.virtualized).toBe(true);
    const visibleCount = mid.endIndex - mid.startIndex;
    expect(mid.topSpacerHeight + visibleCount * TABLE_ROW_HEIGHT + mid.bottomSpacerHeight).toBe(
      totalRows * TABLE_ROW_HEIGHT,
    );
  });
});
