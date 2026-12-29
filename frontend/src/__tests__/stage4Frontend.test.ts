import { afterEach, describe, expect, it, vi } from 'vitest';
import { setUnauthorizedHandler } from '../api/client';
import { subscribeBlockEvents, type SseConnectionState } from '../api/sse';
import { computePopoverPosition, formatFacetValue } from '../components/ColumnPopover';
import {
  computeVirtualRange,
  resolveRowTone,
  TABLE_ROW_HEIGHT,
  VIRTUALIZE_MIN_ROWS,
} from '../components/DataTable';
import { normalizeIpOrCidr } from '../components/IpLookupInput';
import { applyPhoneMaskPaste, normalizePhoneMask } from '../components/PhoneMaskInput';
import {
  formatRtuDisplayNumber,
  isExactPhoneConfirmation,
} from '../components/RtuStatusToggleModal';
import {
  DEFAULT_COLLAPSED_GROUPS,
  parseCollapsedGroups,
  serializeCollapsedGroups,
  toggleCollapsedGroup,
} from '../components/Sidebar';
import { findHighlightRanges, renderHighlightedText } from '../utils/highlightSearch';

describe('DataTable fixed-20px virtualization', () => {
  it('enforces 20px row height and skips virtualization below threshold', () => {
    expect(TABLE_ROW_HEIGHT).toBe(20);

    expect(
      computeVirtualRange({ totalRows: 0, scrollTop: 0, viewportHeight: 600 }),
    ).toEqual({
      virtualized: false,
      startIndex: 0,
      endIndex: 0,
      topSpacerHeight: 0,
      bottomSpacerHeight: 0,
    });

    const smallCount = VIRTUALIZE_MIN_ROWS - 1;
    expect(
      computeVirtualRange({ totalRows: smallCount, scrollTop: 100, viewportHeight: 600 }),
    ).toEqual({
      virtualized: false,
      startIndex: 0,
      endIndex: smallCount,
      topSpacerHeight: 0,
      bottomSpacerHeight: 0,
    });
  });

  it('preserves exact total height (totalRows * 20px) across top, middle, and bottom scroll positions', () => {
    const totalRows = 2500;
    const viewportHeight = 600;
    const headerHeight = 26;

    for (const scrollTop of [0, 26, 400, 12_345, 49_400, 60_000]) {
      const range = computeVirtualRange({
        totalRows,
        scrollTop,
        viewportHeight,
        headerHeight,
      });
      expect(range.virtualized).toBe(true);
      expect(range.startIndex).toBeGreaterThanOrEqual(0);
      expect(range.endIndex).toBeGreaterThanOrEqual(range.startIndex);
      expect(range.endIndex).toBeLessThanOrEqual(totalRows);

      const renderedHeight = (range.endIndex - range.startIndex) * TABLE_ROW_HEIGHT;
      const reconstructedHeight =
        range.topSpacerHeight + renderedHeight + range.bottomSpacerHeight;
      expect(reconstructedHeight).toBe(totalRows * TABLE_ROW_HEIGHT);
      expect(range.endIndex - range.startIndex).toBeLessThanOrEqual(70);
    }
  });

  it('handles zero viewportHeight gracefully via default fallback height', () => {
    const range = computeVirtualRange({
      totalRows: 500,
      scrollTop: 0,
      viewportHeight: 0,
    });
    expect(range.virtualized).toBe(true);
    expect(range.startIndex).toBe(0);
    expect(range.endIndex).toBeGreaterThan(30);
    expect(range.endIndex).toBeLessThan(500);
  });
});

describe('ColumnPopover positioning and facet formatting', () => {
  it('opens downward within viewport bounds and clamps horizontal overflow', () => {
    const pos = computePopoverPosition({ left: 1180, top: 60, bottom: 86 }, 1280, 800);
    expect(pos.top).toBe(88);
    expect(pos.bottom).toBeUndefined();
    expect(pos.left).toBe(1280 - pos.width - 8);
    expect(pos.maxHeight).toBeLessThanOrEqual(430);
  });

  it('flips upward anchored by bottom when near bottom viewport edge', () => {
    const pos = computePopoverPosition({ left: 100, top: 420, bottom: 446 }, 1280, 520);
    expect(pos.top).toBeUndefined();
    expect(pos.bottom).toBe(520 - 420 + 2);
    expect(pos.maxHeight).toBeLessThanOrEqual(420 - 10);
  });

  it('clamps width on very narrow viewports', () => {
    const pos = computePopoverPosition({ left: 20, top: 40, bottom: 64 }, 250, 600);
    expect(pos.width).toBe(234);
    expect(pos.left).toBe(8);
  });

  it('formats phone_local_7 and thousands facet values consistently with table cells', () => {
    expect(formatFacetValue('1234567', 'text', 'phone_local_7')).toBe('123-45-67');
    expect(formatFacetValue('7654321', 'text', 'phone_local_7_bold')).toBe('765-43-21');
    expect(formatFacetValue('12500', 'integer', 'thousands')).toBe(
      new Intl.NumberFormat('ru-RU').format(12500),
    );
  });
});

describe('PhoneMaskInput paste and IpLookupInput port/IPv6 edge cases', () => {
  it('pastes full +7/8 phone numbers and partial masks cleanly from any box', () => {
    const empty = normalizePhoneMask('');
    const full = applyPhoneMaskPaste(empty, 4, '+7 (916) 123-45-67');
    expect(full?.digits.join('')).toBe('9161234567');

    const partialWithCountry = applyPhoneMaskPaste(empty, 0, '+7 (916) 123-45-__');
    expect(partialWithCountry?.digits.join('')).toBe('91612345__');

    const snippet = applyPhoneMaskPaste(normalizePhoneMask('916_______'), 3, '777');
    expect(snippet?.digits.join('')).toBe('916777____');
    expect(snippet?.nextFocusIndex).toBe(6);

    expect(applyPhoneMaskPaste(empty, 0, 'abc-def')).toBeNull();
  });

  it('normalizes bracketed IPv6:port and validates TCP/UDP port bounds strictly', () => {
    expect(normalizeIpOrCidr('[2001:db8::1]:5060')).toBe('2001:db8::1');
    expect(normalizeIpOrCidr('[2001:db8::1]:65535')).toBe('2001:db8::1');
    expect(normalizeIpOrCidr('[2001:db8::1]:0')).toBeNull();
    expect(normalizeIpOrCidr('[2001:db8::1]:65536')).toBeNull();
    expect(normalizeIpOrCidr('192.0.2.10:0')).toBeNull();
    expect(normalizeIpOrCidr('192.0.2.10:99999')).toBeNull();
    expect(normalizeIpOrCidr('192.0.2.10:5061')).toBe('192.0.2.10');
  });
});

describe('highlightSearch edge cases', () => {
  it('does not bridge digits across arbitrary letters in non-phone text', () => {
    expect(findHighlightRanges('Офис 12 - корп 34', '1234')).toEqual([]);
    expect(findHighlightRanges('22.12.2026 07:30:50', '202607')).toEqual([]);
    expect(findHighlightRanges('+7 (495) 123-45-67', '495123')).toEqual([[4, 12]]);
  });

  it('handles Unicode case-folding length expansion without shifting indices', () => {
    // Turkish dotted capital 'İ' (\u0130, len 1) lowercases to 'i\u0307' (len 2)
    const text = 'İTEST 123';
    expect(findHighlightRanges(text, '123')).toEqual([[6, 9]]);
    expect(findHighlightRanges(text, 'test')).toEqual([[1, 5]]);
  });

  it('ignores invalid or overlapping ranges safely in renderHighlightedText', () => {
    expect(renderHighlightedText('abcdef', [[4, 2]])).toBe('abcdef');
    const rendered = renderHighlightedText('abcdef', [
      [1, 4],
      [2, 5],
    ]);
    expect(Array.isArray(rendered)).toBe(true);
  });
});

describe('SSE subscription fallback, session_expired, and non-churning reconnect state', () => {
  const originalEventSource = globalThis.EventSource;
  const originalWindow = globalThis.window;
  const originalFetch = globalThis.fetch;

  afterEach(() => {
    vi.useRealTimers();
    setUnauthorizedHandler(null);
    if (originalEventSource === undefined) {
      delete (globalThis as Record<string, unknown>).EventSource;
    } else {
      globalThis.EventSource = originalEventSource;
    }
    if (originalWindow === undefined) {
      delete (globalThis as Record<string, unknown>).window;
    } else {
      globalThis.window = originalWindow;
    }
    globalThis.fetch = originalFetch;
  });

  it('degrades to reconnecting gracefully when EventSource is unavailable', () => {
    delete (globalThis as Record<string, unknown>).EventSource;
    const states: SseConnectionState[] = [];
    const unsubscribe = subscribeBlockEvents('test_block', {
      onEvent: () => {},
      onStateChange: (s) => states.push(s),
    });
    expect(states).toEqual(['reconnecting']);
    unsubscribe();
  });

  it('handles session_expired immediately and avoids connecting/reconnecting churn across retries', async () => {
    vi.useFakeTimers();
    (globalThis as unknown as { window: typeof globalThis }).window = globalThis;

    type Listener = (ev: MessageEvent) => void;
    const instances: Array<{
      url: string;
      closed: boolean;
      listeners: Record<string, Listener[]>;
      onerror: (() => void) | null;
      emit: (name: string, data?: string) => void;
    }> = [];

    class FakeEventSource {
      url: string;
      closed = false;
      listeners: Record<string, Listener[]> = {};
      onerror: (() => void) | null = null;

      constructor(url: string) {
        this.url = url;
        instances.push(this);
      }

      addEventListener(name: string, fn: Listener) {
        this.listeners[name] = this.listeners[name] ?? [];
        this.listeners[name].push(fn);
      }

      close() {
        this.closed = true;
      }

      emit(name: string, data = '{}') {
        for (const fn of this.listeners[name] ?? []) {
          fn({ data } as MessageEvent);
        }
      }
    }

    (globalThis as unknown as { EventSource: typeof FakeEventSource }).EventSource = FakeEventSource;
    globalThis.fetch = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({ authenticated: true, needs_setup: false, username: 'admin' }),
    }) as unknown as typeof fetch;

    const states: SseConnectionState[] = [];
    const unauthorized = vi.fn();
    setUnauthorizedHandler(unauthorized);

    const unsubscribe = subscribeBlockEvents(
      'test_block',
      {
        onEvent: () => {},
        onStateChange: (s) => states.push(s),
      },
      { connectTimeoutMs: 5000 },
    );

    expect(states).toEqual(['connecting']);
    expect(instances).toHaveLength(1);

    // Connect timeout fires -> transitions to 'reconnecting'
    await vi.advanceTimersByTimeAsync(5000);
    expect(instances[0].closed).toBe(true);
    expect(states).toEqual(['connecting', 'reconnecting']);

    // Retry opens second EventSource, but state stays 'reconnecting' (no churn back to 'connecting')
    await vi.advanceTimersByTimeAsync(2000);
    expect(instances).toHaveLength(2);
    expect(states).toEqual(['connecting', 'reconnecting']);

    // Second attempt succeeds -> transitions to 'live'
    instances[1].emit('connected');
    expect(states).toEqual(['connecting', 'reconnecting', 'live']);

    // Server signals session_expired -> closes stream and notifies unauthorized without reconnecting
    instances[1].emit('session_expired');
    expect(instances[1].closed).toBe(true);
    expect(unauthorized).toHaveBeenCalledTimes(1);

    await vi.advanceTimersByTimeAsync(20_000);
    expect(instances).toHaveLength(2);

    unsubscribe();
  });
});

describe('CSS tokens and Stage 4 styling invariants', () => {
  it('keeps strict 20px table row height token and warning tones', async () => {
    const fsSpecifier = 'node:fs';
    const fsMod = (await import(/* @vite-ignore */ fsSpecifier)) as {
      readFileSync: (file: URL, encoding: string) => string;
    };
    const tokensCss = fsMod.readFileSync(new URL('../styles/tokens.css', import.meta.url), 'utf8');
    const appCss = fsMod.readFileSync(new URL('../styles/app.css', import.meta.url), 'utf8');

    expect(tokensCss).toContain('--table-row-height: 20px;');
    expect(tokensCss).toContain('--font-size-xs:');
    expect(appCss).toContain('.oss-tr.is-tone-critical .oss-td');
    expect(appCss).toContain('.oss-tr.is-tone-critical:hover .oss-td');
    expect(appCss).toContain('.oss-tr.is-tone-critical .oss-td.is-bold-black');
    expect(appCss).toContain('.oss-tr.is-tone-dark .oss-td');
    expect(appCss).toContain('.oss-tr.is-tone-dark:hover .oss-td');
    expect(appCss).toContain('.oss-tr.is-tone-dark .oss-td.is-bold-black');
    expect(appCss).toContain('.oss-cell-action-btn');
    expect(appCss).toContain('.oss-tr.is-tone-warning .oss-td');
    expect(appCss).toContain('.oss-tr.is-tone-warning:hover .oss-td');
    expect(appCss).toContain('.oss-tr.is-tone-neutral .oss-td');
    expect(appCss).toContain('.oss-tr.is-tone-neutral:hover .oss-td');
    expect(appCss).toContain('.oss-toolbar-toggle.tone-warning.is-active');
    expect(appCss).toContain('.oss-toggle-badge.tone-warning');
    expect(appCss).toContain('.oss-chip-text');
    expect(appCss).toContain('.oss-nav-group-toggle');
    expect(appCss).toContain('.oss-nav-group-items.is-collapsed');
    expect(appCss).not.toContain('var(--danger)');
  });
});

describe('Sidebar collapsible group state helpers', () => {
  it('defaults to collapsing iTooLabs, directories, and variables, and preserves explicit overrides', () => {
    expect(Array.from(DEFAULT_COLLAPSED_GROUPS)).toEqual([
      'itoolabs',
      'directories',
      'variables',
    ]);
    expect(Array.from(parseCollapsedGroups(null))).toEqual([
      'itoolabs',
      'directories',
      'variables',
    ]);
    expect(Array.from(parseCollapsedGroups('not-json'))).toEqual([
      'itoolabs',
      'directories',
      'variables',
    ]);
    expect(Array.from(parseCollapsedGroups('{"a":1}'))).toEqual([
      'itoolabs',
      'directories',
      'variables',
    ]);
    // Explicit empty array means user expanded all groups
    expect(Array.from(parseCollapsedGroups('[]'))).toEqual([]);
    expect(Array.from(parseCollapsedGroups('["numbering", "", 42, "rtu"]'))).toEqual([
      'numbering',
      'rtu',
    ]);

    const initial = new Set<string>();
    const afterCollapse = toggleCollapsedGroup(initial, 'numbering');
    expect(initial.size).toBe(0);
    expect(afterCollapse.has('numbering')).toBe(true);

    const afterSecond = toggleCollapsedGroup(afterCollapse, 'directories');
    expect(serializeCollapsedGroups(afterSecond)).toBe('["directories","numbering"]');

    const afterExpand = toggleCollapsedGroup(afterSecond, 'numbering');
    expect(afterExpand.has('numbering')).toBe(false);
    expect(afterExpand.has('directories')).toBe(true);
  });
});

describe('RTU status toggle modal helpers and dark disabled row highlight', () => {
  it('enforces strict Variant B exact phone confirmation without leniency', () => {
    expect(isExactPhoneConfirmation('74951234567', '74951234567')).toBe(true);
    expect(isExactPhoneConfirmation('+74951234567', '74951234567')).toBe(false);
    expect(isExactPhoneConfirmation('+7 (495) 123-45-67', '74951234567')).toBe(false);
    expect(isExactPhoneConfirmation(' 74951234567 ', '74951234567')).toBe(false);
    expect(isExactPhoneConfirmation('84951234567', '74951234567')).toBe(false);
    expect(isExactPhoneConfirmation('7495123456', '74951234567')).toBe(false);
    expect(isExactPhoneConfirmation('', '')).toBe(false);
  });

  it('formats RTU display number and prioritizes critical red over dark disabled tone', () => {
    expect(formatRtuDisplayNumber('+7 (495)', '123-45-67', '74951234567')).toBe('+7 (495) 123-45-67');
    expect(formatRtuDisplayNumber(null, null, '74951234567')).toBe('74951234567');

    const rules = [
      { column: 'operator', equals: 'Нет в реестре МинЦифры', tone: 'critical' as const },
      { column: 'status', equals: 'Неактивно', tone: 'dark' as const },
    ];
    expect(resolveRowTone({ operator: 'ООО Тест', status: 'Активно' }, rules)).toBeNull();
    expect(resolveRowTone({ operator: 'ООО Тест', status: 'Неактивно' }, rules)).toBe('dark');
    expect(
      resolveRowTone({ operator: 'Нет в реестре МинЦифры', status: 'Неактивно' }, rules),
    ).toBe('critical');
  });
});
