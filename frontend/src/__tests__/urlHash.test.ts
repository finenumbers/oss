import { describe, expect, it } from 'vitest';
import { formatBlockHash, parseLocationHash } from '../utils/urlHash';

describe('URL hash parsing & formatting', () => {
  it('parses empty, block, block/view, and settings hashes', () => {
    expect(parseLocationHash('')).toEqual({ kind: 'empty' });
    expect(parseLocationHash('#')).toEqual({ kind: 'empty' });
    expect(parseLocationHash('#/')).toEqual({ kind: 'empty' });

    expect(parseLocationHash('#directories_numbering')).toEqual({
      kind: 'block',
      blockId: 'directories_numbering',
      viewId: null,
    });
    expect(parseLocationHash('#/rtu_equipment/gateways')).toEqual({
      kind: 'block',
      blockId: 'rtu_equipment',
      viewId: 'gateways',
    });
    expect(parseLocationHash('#rtu_equipment/')).toEqual({
      kind: 'block',
      blockId: 'rtu_equipment',
      viewId: null,
    });
    expect(parseLocationHash('#settings/rtu')).toEqual({
      kind: 'settings',
      groupId: 'rtu',
    });
  });

  it('handles percent-encoding and malformed escape sequences safely', () => {
    expect(parseLocationHash('#rtu_equipment/noreg%5Ftrunks')).toEqual({
      kind: 'block',
      blockId: 'rtu_equipment',
      viewId: 'noreg_trunks',
    });
    expect(parseLocationHash('#%E0%A4%A')).toEqual({
      kind: 'block',
      blockId: '%E0%A4%A',
      viewId: null,
    });
  });

  it('formats block and block/view hashes cleanly', () => {
    expect(formatBlockHash('directories_numbering')).toBe('#directories_numbering');
    expect(formatBlockHash('directories_numbering', null)).toBe('#directories_numbering');
    expect(formatBlockHash('rtu_equipment', 'gateways')).toBe('#rtu_equipment/gateways');
  });
});
