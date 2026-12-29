import React, { useCallback, useEffect, useRef, useState } from 'react';
import type {
  BlockMeta,
  ColumnFilter,
  ColumnSpec,
  CustomFilterMap,
  FilterMap,
  RowGapSpec,
  RowHighlightSpec,
  RowRecord,
  SortSpec,
} from '../api/types';
import { isFilterActive } from '../state/useBlockTable';
import { formatIsoDateTimeToRu, formatIsoDateToRu } from '../utils/dateFormat';
import {
  findHighlightRanges,
  findSplitPhoneHighlightRanges,
  renderHighlightedText,
} from '../utils/highlightSearch';
import { formatDecimal2 } from '../utils/numberFormat';
import { ColumnPopover } from './ColumnPopover';
import { FilterIcon } from './Icons';

interface DataTableProps {
  meta: BlockMeta;
  rows: RowRecord[];
  loading: boolean;
  loadingMore: boolean;
  hasMore: boolean;
  globalSearch: string;
  highlightSearch?: string;
  filters: FilterMap;
  customFilters: CustomFilterMap;
  sort: SortSpec | null;
  onApplyFilter: (columnKey: string, filter: ColumnFilter | null) => void;
  onChangeSort: (sort: SortSpec | null) => void;
  onLoadMore: () => void;
  onPopoverLockChange: (locked: boolean) => void;
  onCellAction?: (actionId: string, row: RowRecord, col: ColumnSpec) => void;
}

const groupedNumberFmt = new Intl.NumberFormat('ru-RU');
const LOCAL_PHONE_7_RE = /^\d{7}$/;

// Strictly matches --table-row-height: 20px in tokens.css (project-wide invariant)
export const TABLE_ROW_HEIGHT = 20;
export const VIRTUALIZE_MIN_ROWS = 80;
export const VIRTUAL_OVERSCAN_ROWS = 15;
const DEFAULT_VIEWPORT_HEIGHT = 800;

export interface VirtualRange {
  virtualized: boolean;
  startIndex: number;
  endIndex: number;
  topSpacerHeight: number;
  bottomSpacerHeight: number;
}

export function computeVirtualRange(params: {
  totalRows: number;
  scrollTop: number;
  viewportHeight: number;
  headerHeight?: number;
  rowHeight?: number;
  overscan?: number;
  minRowsToVirtualize?: number;
}): VirtualRange {
  const {
    totalRows,
    scrollTop,
    viewportHeight,
    headerHeight = 0,
    rowHeight = TABLE_ROW_HEIGHT,
    overscan = VIRTUAL_OVERSCAN_ROWS,
    minRowsToVirtualize = VIRTUALIZE_MIN_ROWS,
  } = params;

  if (totalRows <= 0) {
    return {
      virtualized: false,
      startIndex: 0,
      endIndex: 0,
      topSpacerHeight: 0,
      bottomSpacerHeight: 0,
    };
  }

  if (totalRows < minRowsToVirtualize) {
    return {
      virtualized: false,
      startIndex: 0,
      endIndex: totalRows,
      topSpacerHeight: 0,
      bottomSpacerHeight: 0,
    };
  }

  const effectiveViewportH = viewportHeight > 0 ? viewportHeight : DEFAULT_VIEWPORT_HEIGHT;
  const effectiveScrollTop = Math.max(0, scrollTop - Math.max(0, headerHeight));
  const rawStart = Math.floor(effectiveScrollTop / rowHeight) - overscan;
  const startIndex = Math.max(0, Math.min(totalRows, rawStart));
  const visibleCount = Math.ceil(effectiveViewportH / rowHeight) + overscan * 2;
  const endIndex = Math.max(startIndex, Math.min(totalRows, startIndex + visibleCount));

  return {
    virtualized: true,
    startIndex,
    endIndex,
    topSpacerHeight: startIndex * rowHeight,
    bottomSpacerHeight: Math.max(0, totalRows - endIndex) * rowHeight,
  };
}

export function formatCellValue(value: unknown, col: ColumnSpec): string {
  if (value === null || value === undefined) return '';
  if (typeof value === 'boolean') return value ? 'Да' : 'Нет';
  if (col.format === 'phone_local_7' || col.format === 'phone_local_7_bold') {
    const str = String(value).trim();
    if (LOCAL_PHONE_7_RE.test(str)) {
      return `${str.slice(0, 3)}-${str.slice(3, 5)}-${str.slice(5, 7)}`;
    }
    return str;
  }
  if (col.format === 'decimal_2') {
    return formatDecimal2(value);
  }
  if (col.format === 'thousands') {
    const num = typeof value === 'number' ? value : Number(String(value).trim());
    if (Number.isFinite(num)) {
      return groupedNumberFmt.format(num);
    }
  }
  if (col.type === 'date' && typeof value === 'string') {
    return formatIsoDateToRu(value);
  }
  if (col.type === 'datetime' && typeof value === 'string') {
    return formatIsoDateTimeToRu(value);
  }
  return String(value);
}

export function buildCellHref(
  rawValue: unknown,
  template: string | null | undefined,
): string | null {
  if (!template || rawValue === null || rawValue === undefined) return null;
  const trimmed = String(rawValue).trim();
  if (!trimmed) return null;
  const href = template.replace('{value}', encodeURIComponent(trimmed));
  if (!/^https?:\/\//i.test(href)) return null;
  return href;
}

const DIGITS_ONLY_RE = /^\d+$/;

function parseNumericRange(
  row: RowRecord,
  spec: RowGapSpec,
): { from: bigint; to: bigint } | null {
  const prefix = spec.prefix_column ? String(row[spec.prefix_column] ?? '').trim() : '';
  if (spec.prefix_column && !prefix) return null;

  const rawFrom = String(row[spec.from_column] ?? '').trim();
  const rawTo = String(row[spec.to_column] ?? '').trim();
  if (!rawFrom || !rawTo) return null;

  const fromStr = `${prefix}${rawFrom}`;
  const toStr = `${prefix}${rawTo}`;
  if (!DIGITS_ONLY_RE.test(fromStr) || !DIGITS_ONLY_RE.test(toStr)) return null;

  const from = BigInt(fromStr);
  const to = BigInt(toStr);
  return from <= to ? { from, to } : { from: to, to: from };
}

export function hasRowGap(
  prevRow: RowRecord,
  nextRow: RowRecord,
  spec: RowGapSpec | null | undefined,
): boolean {
  if (!spec || spec.kind !== 'numeric_range') return false;
  const prev = parseNumericRange(prevRow, spec);
  const next = parseNumericRange(nextRow, spec);
  if (!prev || !next) return false;
  return !(next.from <= prev.to + 1n && prev.from <= next.to + 1n);
}

export function resolveRowTone(
  row: RowRecord,
  rules: RowHighlightSpec[] | undefined,
): RowHighlightSpec['tone'] | null {
  if (!rules || rules.length === 0) return null;
  for (const rule of rules) {
    const raw = row[rule.column];
    if (raw === null || raw === undefined) continue;
    const actual = String(raw);
    if (rule.case_insensitive) {
      if (actual.trim().toLowerCase() === rule.equals.trim().toLowerCase()) {
        return rule.tone;
      }
    } else if (actual === rule.equals) {
      return rule.tone;
    }
  }
  return null;
}

interface TableRowProps {
  row: RowRecord;
  columns: ColumnSpec[];
  hasGapAfter: boolean;
  tone: RowHighlightSpec['tone'] | null;
  highlightSearch: string;
  hasSplitPhoneCols: boolean;
  onCellAction?: (actionId: string, row: RowRecord, col: ColumnSpec) => void;
}

const TableRow: React.FC<TableRowProps> = React.memo(
  ({ row, columns, hasGapAfter, tone, highlightSearch, hasSplitPhoneCols, onCellAction }) => (
    <tr className={`oss-tr${hasGapAfter ? ' has-gap-after' : ''}${tone ? ` is-tone-${tone}` : ''}`}>
      {columns.map((col) => {
        const text = formatCellValue(row[col.key], col);
        const href = buildCellHref(row[col.key], col.link_template);
        const cellAction = col.cell_action && onCellAction && text ? col.cell_action : null;
        let content: React.ReactNode = text;
        if (highlightSearch && col.searchable && text) {
          const ranges =
            hasSplitPhoneCols && col.key === 'abc'
              ? findSplitPhoneHighlightRanges(
                  text,
                  highlightSearch,
                  'abc',
                  String(row.local_number ?? ''),
                )
              : hasSplitPhoneCols && col.key === 'local_number'
                ? findSplitPhoneHighlightRanges(
                    text,
                    highlightSearch,
                    'local',
                    String(row.abc ?? ''),
                  )
                : findHighlightRanges(text, highlightSearch);
          if (ranges.length > 0) {
            content = renderHighlightedText(text, ranges);
          }
        }
        const isMono =
          col.format === 'mono' ||
          col.format === 'mono_bold' ||
          col.format === 'phone_local_7' ||
          col.format === 'phone_local_7_bold' ||
          col.format === 'thousands' ||
          col.format === 'decimal_2' ||
          col.type === 'integer' ||
          col.type === 'number' ||
          col.type === 'date' ||
          col.type === 'datetime';
        const isBoldBlack =
          col.format === 'phone_local_7_bold' || col.format === 'mono_bold';
        return (
          <td
            key={col.key}
            className={`oss-td align-${col.align} ${isMono ? 'is-tabular' : ''} ${isBoldBlack ? 'is-bold-black' : ''}`}
            title={text || undefined}
          >
            {href ? (
              <a
                href={href}
                target="_blank"
                rel="noopener noreferrer"
                className="oss-cell-link"
              >
                {content}
              </a>
            ) : cellAction ? (
              <button
                type="button"
                className={
                  cellAction === 'open_smg_antifraud'
                    ? `oss-cell-action-btn oss-af-cell-btn ${
                        text === 'Пропущен' || text === 'Accept'
                          ? 'is-af-accept'
                          : text === 'Заблокирован' || text === 'Reject'
                            ? 'is-af-reject'
                            : text === 'Отказ не применён' ||
                                text === 'Нет ответа' ||
                                text === 'Снят без ответа' ||
                                text === 'Timeout' ||
                                text === 'Ошибка' ||
                                text === 'Запрос'
                              ? 'is-af-warn'
                              : 'is-af-none'
                      }`
                    : cellAction === 'open_smg_parking_packet'
                      ? 'oss-cell-action-btn oss-af-cell-btn is-parking-packet'
                      : `oss-cell-action-btn ${text === 'Неактивно' ? 'is-inactive' : 'is-active'}`
                }
                onClick={() => onCellAction?.(cellAction, row, col)}
                title={
                  cellAction === 'open_smg_antifraud'
                    ? 'Нажмите, чтобы открыть полные АнтиФрод-данные из Syslog по этому звонку'
                    : cellAction === 'open_smg_parking_packet'
                      ? 'Нажмите, чтобы открыть все атрибуты и исходный RADIUS-пакет паркинга'
                      : text === 'Активно'
                        ? 'Нажмите, чтобы выключить оборудование в РТУ'
                        : text === 'Неактивно'
                          ? 'Нажмите, чтобы включить оборудование в РТУ'
                          : text
                }
                aria-haspopup="dialog"
              >
                {content}
              </button>
            ) : (
              content
            )}
          </td>
        );
      })}
    </tr>
  ),
);

TableRow.displayName = 'TableRow';

interface OpenPopoverState {
  column: ColumnSpec;
  anchorRect: DOMRect;
  anchorEl: HTMLElement;
  triggerEl: HTMLButtonElement;
}

export const DataTable: React.FC<DataTableProps> = ({
  meta,
  rows,
  loading,
  loadingMore,
  hasMore,
  globalSearch,
  highlightSearch = '',
  filters,
  customFilters,
  sort,
  onApplyFilter,
  onChangeSort,
  onLoadMore,
  onPopoverLockChange,
  onCellAction,
}) => {
  const viewportRef = useRef<HTMLDivElement | null>(null);
  const theadRef = useRef<HTMLTableSectionElement | null>(null);
  const sentinelRef = useRef<HTMLDivElement | null>(null);
  const onLoadMoreRef = useRef(onLoadMore);
  onLoadMoreRef.current = onLoadMore;
  const [openPopover, setOpenPopover] = useState<OpenPopoverState | null>(null);
  const openPopoverRef = useRef<OpenPopoverState | null>(null);
  openPopoverRef.current = openPopover;
  const [scrollMetrics, setScrollMetrics] = useState({
    scrollTop: 0,
    viewportHeight: DEFAULT_VIEWPORT_HEIGHT,
    headerHeight: 0,
  });

  // Close popover and reset scroll when switching blocks or logical views
  useEffect(() => {
    setOpenPopover(null);
    if (viewportRef.current) {
      viewportRef.current.scrollTop = 0;
      viewportRef.current.scrollLeft = 0;
    }
    setScrollMetrics((prev) =>
      prev.scrollTop === 0 ? prev : { ...prev, scrollTop: 0 },
    );
  }, [meta.id, meta.active_view]);

  // Close open filter popover if a dynamic column disappears after settings change
  useEffect(() => {
    setOpenPopover((prev) =>
      prev && !meta.columns.some((c) => c.key === prev.column.key) ? null : prev,
    );
  }, [meta.columns]);

  // Measure viewport & track vertical scroll (rAF-throttled) for fixed-20px row virtualization
  useEffect(() => {
    const viewport = viewportRef.current;
    if (!viewport) return;

    let rafId: number | null = null;
    const syncMetrics = () => {
      rafId = null;
      const nextTop = viewport.scrollTop;
      const nextHeight = viewport.clientHeight || DEFAULT_VIEWPORT_HEIGHT;
      const nextHeader = theadRef.current?.offsetHeight ?? 0;
      setScrollMetrics((prev) => {
        if (
          prev.viewportHeight === nextHeight &&
          prev.headerHeight === nextHeader &&
          Math.floor(prev.scrollTop / TABLE_ROW_HEIGHT) === Math.floor(nextTop / TABLE_ROW_HEIGHT)
        ) {
          return prev;
        }
        return {
          scrollTop: nextTop,
          viewportHeight: nextHeight,
          headerHeight: nextHeader,
        };
      });
    };

    const scheduleSync = () => {
      if (rafId !== null) return;
      rafId = window.requestAnimationFrame(syncMetrics);
    };

    syncMetrics();
    viewport.addEventListener('scroll', scheduleSync, { passive: true });
    window.addEventListener('resize', scheduleSync, { passive: true });

    let resizeObserver: ResizeObserver | null = null;
    if (typeof ResizeObserver !== 'undefined') {
      resizeObserver = new ResizeObserver(scheduleSync);
      resizeObserver.observe(viewport);
    }

    return () => {
      if (rafId !== null) {
        window.cancelAnimationFrame(rafId);
      }
      viewport.removeEventListener('scroll', scheduleSync);
      window.removeEventListener('resize', scheduleSync);
      resizeObserver?.disconnect();
    };
  }, [meta.id, meta.active_view]);

  // Clamp scrollTop if filtered result set shrinks shorter than current scroll position
  useEffect(() => {
    const viewport = viewportRef.current;
    if (!viewport) return;
    const maxBodyScroll = rows.length * TABLE_ROW_HEIGHT;
    if (viewport.scrollTop > maxBodyScroll) {
      viewport.scrollTop = 0;
      setScrollMetrics((prev) =>
        prev.scrollTop === 0 ? prev : { ...prev, scrollTop: 0 },
      );
    }
  }, [rows.length]);

  // Notify table hook so SSE refreshes pause while popover is open
  useEffect(() => {
    onPopoverLockChange(openPopover !== null);
    return () => onPopoverLockChange(false);
  }, [openPopover, onPopoverLockChange]);

  // Infinite scroll trigger (chunks of 100 rows)
  useEffect(() => {
    const viewport = viewportRef.current;
    const sentinel = sentinelRef.current;
    if (!viewport || !sentinel || !hasMore) return;

    const observer = new IntersectionObserver(
      (entries) => {
        if (entries[0]?.isIntersecting) {
          onLoadMoreRef.current();
        }
      },
      {
        root: viewport,
        rootMargin: '240px 0px',
        threshold: 0,
      },
    );
    observer.observe(sentinel);
    return () => observer.disconnect();
  }, [hasMore, rows.length]);

  const handleHeaderTriggerClick = useCallback(
    (col: ColumnSpec, e: React.MouseEvent<HTMLButtonElement>) => {
      if (!col.filterable && !col.sortable) return;
      const triggerEl = e.currentTarget;
      const anchorEl = triggerEl.closest('th') ?? triggerEl;
      const rect = anchorEl.getBoundingClientRect();
      setOpenPopover((prev) =>
        prev && prev.column.key === col.key
          ? null
          : { column: col, anchorRect: rect, anchorEl, triggerEl },
      );
    },
    [],
  );

  const handleClosePopover = useCallback((opts?: { restoreFocus?: boolean }) => {
    const triggerEl = opts?.restoreFocus ? openPopoverRef.current?.triggerEl : null;
    setOpenPopover(null);
    if (triggerEl && triggerEl.isConnected) {
      window.requestAnimationFrame(() => {
        if (triggerEl.isConnected) {
          triggerEl.focus();
        }
      });
    }
  }, []);

  const activeHighlight = highlightSearch.trim();
  const hasSplitPhoneCols =
    meta.columns.some((c) => c.key === 'abc') &&
    meta.columns.some((c) => c.key === 'local_number');

  const virtualRange = computeVirtualRange({
    totalRows: rows.length,
    scrollTop: scrollMetrics.scrollTop,
    viewportHeight: scrollMetrics.viewportHeight,
    headerHeight: scrollMetrics.headerHeight,
  });
  const visibleRows = virtualRange.virtualized
    ? rows.slice(virtualRange.startIndex, virtualRange.endIndex)
    : rows;

  return (
    <div ref={viewportRef} className="oss-table-viewport">
      <table className="oss-table">
        <colgroup>
          {meta.columns.map((col) => (
            <col
              key={col.key}
              style={{
                width: col.width ? `${col.width}px` : undefined,
                minWidth: `${col.min_width}px`,
              }}
            />
          ))}
        </colgroup>
        <thead ref={theadRef} className="oss-thead">
          <tr>
            {meta.columns.map((col) => {
              const filtered = isFilterActive(filters[col.key]);
              const isSorted = sort?.column === col.key;
              const sortDir = isSorted ? sort.direction : null;
              const isOpen = openPopover?.column.key === col.key;
              const interactive = col.filterable || col.sortable;

              return (
                <th
                  key={col.key}
                  scope="col"
                  className={`oss-th align-${col.align} ${interactive ? 'is-interactive' : ''} ${filtered ? 'is-filtered' : ''} ${isOpen ? 'is-open' : ''}`}
                  style={{ minWidth: `${col.min_width}px` }}
                  aria-sort={
                    col.sortable
                      ? sortDir === 'asc'
                        ? 'ascending'
                        : sortDir === 'desc'
                          ? 'descending'
                          : 'none'
                      : undefined
                  }
                >
                  {interactive ? (
                    <button
                      type="button"
                      className="oss-th-trigger"
                      aria-haspopup="dialog"
                      aria-expanded={isOpen}
                      aria-label={`${col.label} — сортировка и фильтр`}
                      title={`${col.label} — нажмите для поиска и сортировки`}
                      onClick={(e) => handleHeaderTriggerClick(col, e)}
                    >
                      <span className="oss-th-label">{col.label}</span>
                      <span className="oss-th-icons">
                        {sortDir && (
                          <span className="oss-sort-arrow" aria-hidden="true">
                            {sortDir === 'asc' ? '↑' : '↓'}
                          </span>
                        )}
                        {col.filterable && (
                          <FilterIcon
                            className={`oss-filter-icon ${filtered ? 'is-active' : ''}`}
                          />
                        )}
                      </span>
                    </button>
                  ) : (
                    <div className="oss-th-inner" title={col.label}>
                      <span className="oss-th-label">{col.label}</span>
                    </div>
                  )}
                </th>
              );
            })}
          </tr>
        </thead>
        <tbody>
          {virtualRange.topSpacerHeight > 0 && (
            <tr className="oss-virtual-spacer" aria-hidden="true">
              <td
                colSpan={meta.columns.length}
                style={{ height: virtualRange.topSpacerHeight }}
              />
            </tr>
          )}
          {visibleRows.map((row, localIndex) => {
            const absIndex = virtualRange.startIndex + localIndex;
            const pkValue = row[meta.pk_column];
            const rowKey =
              pkValue !== null && pkValue !== undefined && pkValue !== ''
                ? String(pkValue)
                : `row-${absIndex}`;
            const nextRow = absIndex + 1 < rows.length ? rows[absIndex + 1] : undefined;
            const gapAfter = Boolean(nextRow && hasRowGap(row, nextRow, meta.row_gap));
            const rowTone = resolveRowTone(row, meta.row_highlights);
            return (
              <TableRow
                key={rowKey}
                row={row}
                columns={meta.columns}
                hasGapAfter={gapAfter}
                tone={rowTone}
                highlightSearch={activeHighlight}
                hasSplitPhoneCols={hasSplitPhoneCols}
                onCellAction={onCellAction}
              />
            );
          })}
          {virtualRange.bottomSpacerHeight > 0 && (
            <tr className="oss-virtual-spacer" aria-hidden="true">
              <td
                colSpan={meta.columns.length}
                style={{ height: virtualRange.bottomSpacerHeight }}
              />
            </tr>
          )}
          {!loading && rows.length === 0 && (
            <tr>
              <td colSpan={meta.columns.length} className="oss-empty-row">
                Нет данных по текущим параметрам поиска
              </td>
            </tr>
          )}
        </tbody>
      </table>

      {loading && rows.length === 0 && (
        <div className="oss-table-status">Загрузка данных...</div>
      )}

      {hasMore && (
        <div ref={sentinelRef} className="oss-scroll-sentinel">
          {loadingMore ? (
            <span>Загрузка следующих {meta.page_size} строк...</span>
          ) : (
            <button type="button" className="oss-link-btn" onClick={onLoadMore}>
              Загрузить ещё {meta.page_size} строк
            </button>
          )}
        </div>
      )}

      {openPopover && (
        <ColumnPopover
          key={`${meta.id}:${meta.active_view ?? ''}:${openPopover.column.key}`}
          blockId={meta.id}
          activeView={meta.active_view ?? undefined}
          column={openPopover.column}
          anchorRect={openPopover.anchorRect}
          anchorEl={openPopover.anchorEl}
          scrollContainer={viewportRef.current}
          globalSearch={globalSearch}
          allFilters={filters}
          customFilters={customFilters}
          currentFilter={filters[openPopover.column.key]}
          currentSort={sort}
          onApplyFilter={(flt) => onApplyFilter(openPopover.column.key, flt)}
          onChangeSort={onChangeSort}
          onClose={handleClosePopover}
        />
      )}
    </div>
  );
};
