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
}

const groupedNumberFmt = new Intl.NumberFormat('ru-RU');
const LOCAL_PHONE_7_RE = /^\d{7}$/;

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
    if (raw !== null && raw !== undefined && String(raw) === rule.equals) {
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
}

const TableRow: React.FC<TableRowProps> = React.memo(
  ({ row, columns, hasGapAfter, tone, highlightSearch, hasSplitPhoneCols }) => (
    <tr className={`oss-tr${hasGapAfter ? ' has-gap-after' : ''}${tone ? ` is-tone-${tone}` : ''}`}>
      {columns.map((col) => {
        const text = formatCellValue(row[col.key], col);
        const href = buildCellHref(row[col.key], col.link_template);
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
}) => {
  const viewportRef = useRef<HTMLDivElement | null>(null);
  const sentinelRef = useRef<HTMLDivElement | null>(null);
  const onLoadMoreRef = useRef(onLoadMore);
  onLoadMoreRef.current = onLoadMore;
  const [openPopover, setOpenPopover] = useState<OpenPopoverState | null>(null);
  const openPopoverRef = useRef<OpenPopoverState | null>(null);
  openPopoverRef.current = openPopover;

  // Close popover and reset scroll when switching blocks or logical views
  useEffect(() => {
    setOpenPopover(null);
    if (viewportRef.current) {
      viewportRef.current.scrollTop = 0;
      viewportRef.current.scrollLeft = 0;
    }
  }, [meta.id, meta.active_view]);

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
        <thead className="oss-thead">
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
          {rows.map((row, index) => {
            const pkValue = row[meta.pk_column];
            const rowKey =
              pkValue !== null && pkValue !== undefined && pkValue !== ''
                ? String(pkValue)
                : `row-${index}`;
            const nextRow = index + 1 < rows.length ? rows[index + 1] : undefined;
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
              />
            );
          })}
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
