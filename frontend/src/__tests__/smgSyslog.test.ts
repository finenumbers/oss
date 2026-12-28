import { describe, expect, it } from 'vitest';
import { formatBytesCompact } from '../components/SmgSyslogArchivesView';

describe('SmgSyslogArchivesView helpers', () => {
  it('formats byte counts compactly in Russian units', () => {
    expect(formatBytesCompact(null)).toBe('—');
    expect(formatBytesCompact(512)).toBe('512 Б');
    expect(formatBytesCompact(2048)).toBe('2.0 КБ');
    expect(formatBytesCompact(5 * 1024 * 1024)).toBe('5.00 МБ');
    expect(formatBytesCompact(2.5 * 1024 * 1024 * 1024)).toBe('2.50 ГБ');
  });
});
