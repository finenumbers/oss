import { describe, expect, it } from 'vitest';
import type { ColumnSpec, RowGapSpec, RowHighlightSpec } from '../api/types';
import { formatFacetValue } from '../components/ColumnPopover';
import {
  buildCellHref,
  formatCellValue,
  hasRowGap,
  resolveRowTone,
} from '../components/DataTable';
import { formatPhoneMaskChip, hasActivePhoneMask } from '../components/PhoneMaskInput';
import { summarizeFilter } from '../components/Toolbar';
import { isFilterActive } from '../state/useBlockTable';
import { formatDecimal2 } from '../utils/numberFormat';

function makeCol(overrides: Partial<ColumnSpec> = {}): ColumnSpec {
  return {
    key: 'col',
    label: 'Col',
    type: 'text',
    width: null,
    min_width: 80,
    align: 'left',
    searchable: true,
    filterable: true,
    facetable: true,
    sortable: true,
    format: null,
    ...overrides,
  };
}

describe('Boolean facet labels, filter summaries, and phone masks', () => {
  it('formats boolean facet values as Russian Да / Нет', () => {
    expect(formatFacetValue('true', 'boolean')).toBe('Да');
    expect(formatFacetValue('FALSE', 'boolean')).toBe('Нет');
    expect(formatFacetValue('true', 'text')).toBe('true');
    expect(formatFacetValue('other', 'boolean')).toBe('other');
    expect(formatFacetValue('2026-12-22', 'date')).toBe('22.12.2026');
    expect(formatFacetValue('2026-12-22T07:30:50', 'datetime')).toBe('22.12.2026 07:30:50');
    expect(formatFacetValue('0', 'number', 'decimal_2')).toBe('0.00');
    expect(formatFacetValue('1200.5', 'number', 'decimal_2')).toBe('1 200.50');
  });

  it('summarizes column filters including boolean values and ranges', () => {
    expect(summarizeFilter({ values: ['true'] }, 'boolean')).toBe('Да');
    expect(summarizeFilter({ values: ['false'] }, 'boolean')).toBe('Нет');
    expect(summarizeFilter({ values: ['true', 'false'] }, 'boolean')).toBe('2 знач.');
    expect(summarizeFilter({ include_null: true }, 'text')).toBe('(Пусто)');
    expect(summarizeFilter({ contains: 'МТС' }, 'text')).toBe('«МТС»');
    expect(summarizeFilter({ min_value: '100', max_value: '500' }, 'integer')).toBe('100..500');
    expect(summarizeFilter({ min_value: '2026-12-01', max_value: '2026-12-22' }, 'date')).toBe(
      '01.12.2026..22.12.2026',
    );
    expect(summarizeFilter({ min_value: '20', max_value: '1200' }, 'number', 'decimal_2')).toBe(
      '20.00..1 200.00',
    );
  });

  it('detects active filters accurately', () => {
    expect(isFilterActive(undefined)).toBe(false);
    expect(isFilterActive({})).toBe(false);
    expect(isFilterActive({ contains: '   ', values: [] })).toBe(false);
    expect(isFilterActive({ contains: 'abc' })).toBe(true);
    expect(isFilterActive({ values: ['true'] })).toBe(true);
    expect(isFilterActive({ include_null: true })).toBe(true);
    expect(isFilterActive({ min_value: '10' })).toBe(true);
  });

  it('formats and validates 10-digit phone masks', () => {
    expect(hasActivePhoneMask(undefined)).toBe(false);
    expect(hasActivePhoneMask('__________')).toBe(false);
    expect(hasActivePhoneMask('916_______')).toBe(true);
    expect(formatPhoneMaskChip('9161234567')).toBe('(916) 123-45-67');
    expect(formatPhoneMaskChip('___77777__')).toBe('(___) 777-77-__');
  });
});

describe('DataTable cell formatting, safe links, row gaps, and highlights', () => {
  it('formats cells according to column type and format', () => {
    expect(formatCellValue(true, makeCol({ type: 'boolean' }))).toBe('Да');
    expect(formatCellValue(false, makeCol({ type: 'boolean' }))).toBe('Нет');
    expect(formatCellValue('1234567', makeCol({ format: 'phone_local_7' }))).toBe('123-45-67');
    expect(formatCellValue('2026-12-22', makeCol({ type: 'date' }))).toBe('22.12.2026');
    expect(formatCellValue('2026-12-20T16:40:18Z', makeCol({ type: 'datetime' }))).toBe(
      '20.12.2026 16:40:18',
    );
    expect(formatCellValue(0, makeCol({ type: 'number', format: 'decimal_2' }))).toBe('0.00');
    expect(formatCellValue(1.8, makeCol({ type: 'number', format: 'decimal_2' }))).toBe('1.80');
    expect(formatCellValue(20, makeCol({ type: 'number', format: 'decimal_2' }))).toBe('20.00');
    expect(formatCellValue(1200, makeCol({ type: 'number', format: 'decimal_2' }))).toBe('1 200.00');
    expect(formatDecimal2(1234567.89)).toBe('1 234 567.89');
    expect(formatDecimal2(-0.001)).toBe('0.00');
    expect(formatCellValue(null, makeCol({ type: 'number', format: 'decimal_2' }))).toBe('');
    expect(formatCellValue(null, makeCol())).toBe('');
  });

  it('builds safe http/https links and rejects javascript: URLs', () => {
    expect(buildCellHref('12345', 'https://bgp.he.net/AS{value}')).toBe('https://bgp.he.net/AS12345');
    expect(buildCellHref('a/b c', 'https://example.com/?q={value}')).toBe(
      'https://example.com/?q=a%2Fb%20c',
    );
    expect(buildCellHref('alert(1)', 'javascript:{value}')).toBeNull();
    expect(buildCellHref('', 'https://example.com/{value}')).toBeNull();
  });

  it('detects numeric range gaps between adjacent rows', () => {
    const spec: RowGapSpec = {
      kind: 'numeric_range',
      prefix_column: 'abc',
      from_column: 'range_from',
      to_column: 'range_to',
      label: null,
    };
    const r1 = { abc: '495', range_from: '0000000', range_to: '0000999' };
    const r2 = { abc: '495', range_from: '0001000', range_to: '0001999' };
    const r3 = { abc: '495', range_from: '0002500', range_to: '0002999' };
    expect(hasRowGap(r1, r2, spec)).toBe(false);
    expect(hasRowGap(r2, r3, spec)).toBe(true);
  });

  it('prioritizes muted tone over danger for disabled RTU trunks', () => {
    const rules: RowHighlightSpec[] = [
      { column: 'enabled', equals: 'false', tone: 'muted' },
      { column: 'reg_state', equals: 'Нет регистрации', tone: 'danger' },
    ];
    expect(resolveRowTone({ enabled: false, reg_state: 'Нет регистрации' }, rules)).toBe('muted');
    expect(resolveRowTone({ enabled: true, reg_state: 'Нет регистрации' }, rules)).toBe('danger');
    expect(resolveRowTone({ enabled: true, reg_state: 'Зарегистрирован' }, rules)).toBeNull();
  });

  it('highlights Phantom calls with success tone ahead of trying/muted rules', () => {
    const activeRules: RowHighlightSpec[] = [
      { column: 'category', equals: 'Фантомный', tone: 'success' },
      { column: 'call_state', equals: 'Соединение', tone: 'info' },
    ];
    expect(resolveRowTone({ category: 'Фантомный', call_state: 'Соединение' }, activeRules)).toBe('success');
    expect(resolveRowTone({ category: 'Исходящий', call_state: 'Соединение' }, activeRules)).toBe('info');
    expect(resolveRowTone({ category: 'Входящий', call_state: 'Соединение установлено' }, activeRules)).toBeNull();

    const cdrRules: RowHighlightSpec[] = [
      { column: 'category', equals: 'Фантомный', tone: 'success' },
      { column: 'last_cdr', equals: 'false', tone: 'muted' },
    ];
    expect(resolveRowTone({ category: 'Фантомный', last_cdr: false }, cdrRules)).toBe('success');
    expect(resolveRowTone({ category: 'Исходящий', last_cdr: false }, cdrRules)).toBe('muted');
  });

  it('highlights RTU numbers missing Mintsifry registry with critical tone ahead of muted', () => {
    const rtuNumbersRules: RowHighlightSpec[] = [
      { column: 'operator', equals: 'Нет в реестре МинЦифры', tone: 'critical' },
      { column: 'geography', equals: 'Нет в реестре МинЦифры', tone: 'critical' },
      { column: 'status', equals: 'Неактивно', tone: 'muted' },
    ];
    expect(
      resolveRowTone(
        {
          operator: 'Нет в реестре МинЦифры',
          geography: 'Нет в реестре МинЦифры',
          status: 'Неактивно',
        },
        rtuNumbersRules,
      ),
    ).toBe('critical');
    expect(
      resolveRowTone(
        {
          operator: 'ООО ТестОператор',
          geography: 'Новосибирская область',
          status: 'Неактивно',
        },
        rtuNumbersRules,
      ),
    ).toBe('muted');
    expect(
      resolveRowTone(
        {
          operator: 'ООО ТестОператор',
          geography: 'Новосибирская область',
          status: 'Активно',
        },
        rtuNumbersRules,
      ),
    ).toBeNull();
  });

  it('highlights OPRS networks by carrier name case-insensitively', () => {
    const oprsRules: RowHighlightSpec[] = [
      { column: 'network', equals: 'Билайн', tone: 'warning', case_insensitive: true },
      { column: 'network', equals: 'МТС', tone: 'danger', case_insensitive: true },
      { column: 'network', equals: 'Мегафон', tone: 'success', case_insensitive: true },
      { column: 'network', equals: 'Т2', tone: 'neutral', case_insensitive: true },
      { column: 'network', equals: 'T2', tone: 'neutral', case_insensitive: true },
    ];
    expect(resolveRowTone({ network: 'Билайн' }, oprsRules)).toBe('warning');
    expect(resolveRowTone({ network: 'билайн' }, oprsRules)).toBe('warning');
    expect(resolveRowTone({ network: 'МТС' }, oprsRules)).toBe('danger');
    expect(resolveRowTone({ network: 'мтс' }, oprsRules)).toBe('danger');
    expect(resolveRowTone({ network: 'Мегафон' }, oprsRules)).toBe('success');
    expect(resolveRowTone({ network: 'МегаФон' }, oprsRules)).toBe('success');
    expect(resolveRowTone({ network: 'Т2' }, oprsRules)).toBe('neutral');
    expect(resolveRowTone({ network: 'T2' }, oprsRules)).toBe('neutral');
    expect(resolveRowTone({ network: 'Прочие' }, oprsRules)).toBeNull();
  });

  it('prioritizes missing Mintsifry critical red ahead of OPRS carrier colors in RTU Marking', () => {
    const rtuMarkingRules: RowHighlightSpec[] = [
      { column: 'b_operator', equals: 'Нет в реестре МинЦифры', tone: 'critical' },
      { column: 'oprs_network', equals: 'Билайн', tone: 'warning', case_insensitive: true },
      { column: 'oprs_network', equals: 'МТС', tone: 'danger', case_insensitive: true },
      { column: 'oprs_network', equals: 'Мегафон', tone: 'success', case_insensitive: true },
      { column: 'oprs_network', equals: 'Т2', tone: 'neutral', case_insensitive: true },
      { column: 'oprs_network', equals: 'T2', tone: 'neutral', case_insensitive: true },
    ];
    expect(
      resolveRowTone({ b_operator: 'Нет в реестре МинЦифры', oprs_network: 'МТС' }, rtuMarkingRules),
    ).toBe('critical');
    expect(
      resolveRowTone({ b_operator: 'ПАО Билайн Тест', oprs_network: 'Билайн' }, rtuMarkingRules),
    ).toBe('warning');
    expect(
      resolveRowTone({ b_operator: 'ПАО МТС Тест', oprs_network: 'МТС' }, rtuMarkingRules),
    ).toBe('danger');
    expect(
      resolveRowTone({ b_operator: 'ПАО Мегафон Тест', oprs_network: 'МегаФон' }, rtuMarkingRules),
    ).toBe('success');
    expect(
      resolveRowTone({ b_operator: 'ООО Т2 Тест', oprs_network: 'Т2' }, rtuMarkingRules),
    ).toBe('neutral');
    expect(
      resolveRowTone({ b_operator: 'ООО Прочий', oprs_network: 'Внешние сети' }, rtuMarkingRules),
    ).toBeNull();
    expect(
      resolveRowTone({ b_operator: 'ООО Прочий', oprs_network: null }, rtuMarkingRules),
    ).toBeNull();
  });
});
