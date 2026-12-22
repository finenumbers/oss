import React, { useEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { fetchColumnFacets } from '../api/client';
import type {
  ColumnFilter,
  ColumnSpec,
  ColumnType,
  CustomFilterMap,
  FacetBounds,
  FacetItem,
  FilterMap,
  SortSpec,
} from '../api/types';
import { formatIsoDateTimeToRu, formatIsoDateToRu } from '../utils/dateFormat';
import { formatDecimal2 } from '../utils/numberFormat';

interface ColumnPopoverProps {
  blockId: string;
  activeView?: string;
  column: ColumnSpec;
  anchorRect: DOMRect;
  anchorEl?: HTMLElement | null;
  scrollContainer?: HTMLElement | null;
  globalSearch: string;
  allFilters: FilterMap;
  customFilters: CustomFilterMap;
  currentFilter: ColumnFilter | undefined;
  currentSort: SortSpec | null;
  onApplyFilter: (filter: ColumnFilter | null) => void;
  onChangeSort: (sort: SortSpec | null) => void;
  onClose: (options?: { restoreFocus?: boolean }) => void;
}

const POPOVER_WIDTH = 272;
const POPOVER_MAX_HEIGHT = 430;
const FACET_PAGE_SIZE = 50;
const countFmt = new Intl.NumberFormat('ru-RU');
const LOCAL_PHONE_7_RE = /^\d{7}$/;

export interface PopoverPosition {
  left: number;
  top?: number;
  bottom?: number;
  width: number;
  maxHeight: number;
}

export function formatFacetValue(
  value: string,
  columnType?: ColumnType,
  columnFormat?: string | null,
): string {
  if (columnType === 'boolean') {
    const lower = value.trim().toLowerCase();
    if (lower === 'true') return 'Да';
    if (lower === 'false') return 'Нет';
  }
  if (columnFormat === 'phone_local_7' || columnFormat === 'phone_local_7_bold') {
    const str = value.trim();
    if (LOCAL_PHONE_7_RE.test(str)) {
      return `${str.slice(0, 3)}-${str.slice(3, 5)}-${str.slice(5, 7)}`;
    }
    return str;
  }
  if (columnFormat === 'decimal_2') {
    return formatDecimal2(value);
  }
  if (columnFormat === 'thousands') {
    const num = Number(value.trim());
    if (Number.isFinite(num)) {
      return countFmt.format(num);
    }
  }
  if (columnType === 'date') {
    return formatIsoDateToRu(value);
  }
  if (columnType === 'datetime') {
    return formatIsoDateTimeToRu(value);
  }
  return value;
}

export function computePopoverPosition(
  rect: Pick<DOMRect, 'left' | 'top' | 'bottom'>,
  viewportW: number = window.innerWidth,
  viewportH: number = window.innerHeight,
): PopoverPosition {
  const margin = 8;
  const width = Math.max(200, Math.min(POPOVER_WIDTH, viewportW - margin * 2));
  let left = rect.left;
  if (left + width > viewportW - margin) {
    left = Math.max(margin, viewportW - width - margin);
  }
  if (left < margin) {
    left = margin;
  }

  const spaceBelow = viewportH - rect.bottom - margin - 2;
  const spaceAbove = rect.top - margin - 2;
  const openUpward = spaceBelow < 220 && spaceAbove > spaceBelow;

  if (openUpward) {
    return {
      left,
      bottom: Math.max(margin, viewportH - rect.top + 2),
      width,
      maxHeight: Math.max(140, Math.min(POPOVER_MAX_HEIGHT, spaceAbove)),
    };
  }

  return {
    left,
    top: Math.max(margin, rect.bottom + 2),
    width,
    maxHeight: Math.max(140, Math.min(POPOVER_MAX_HEIGHT, spaceBelow)),
  };
}

export const ColumnPopover: React.FC<ColumnPopoverProps> = ({
  blockId,
  activeView,
  column,
  anchorRect,
  anchorEl,
  scrollContainer,
  globalSearch,
  allFilters,
  customFilters,
  currentFilter,
  currentSort,
  onApplyFilter,
  onChangeSort,
  onClose,
}) => {
  const popoverRef = useRef<HTMLDivElement | null>(null);
  const searchInputRef = useRef<HTMLInputElement | null>(null);
  const firstSortBtnRef = useRef<HTMLButtonElement | null>(null);
  const loadMoreAbortRef = useRef<AbortController | null>(null);
  const queryVersionRef = useRef(0);
  const nextFacetOffsetRef = useRef(0);

  const [containsText, setContainsText] = useState(currentFilter?.contains ?? '');
  const [facetSearch, setFacetSearch] = useState(currentFilter?.contains ?? '');
  const [selectedValues, setSelectedValues] = useState<Set<string>>(
    () => new Set(currentFilter?.values ?? []),
  );
  const [includeNull, setIncludeNull] = useState(Boolean(currentFilter?.include_null));
  const [minVal, setMinVal] = useState(currentFilter?.min_value ?? '');
  const [maxVal, setMaxVal] = useState(currentFilter?.max_value ?? '');

  const [items, setItems] = useState<FacetItem[]>([]);
  const [bounds, setBounds] = useState<FacetBounds | null>(null);
  const [hasMore, setHasMore] = useState(false);
  const [distinctTotal, setDistinctTotal] = useState(0);
  const [loadingFacets, setLoadingFacets] = useState(false);
  const [loadingMoreFacets, setLoadingMoreFacets] = useState(false);
  const [facetError, setFacetError] = useState<string | null>(null);
  const [loadMoreError, setLoadMoreError] = useState<string | null>(null);
  const [position, setPosition] = useState<PopoverPosition>(() =>
    computePopoverPosition(anchorRect),
  );

  const supportsRange =
    column.filterable &&
    (column.type === 'integer' ||
      column.type === 'number' ||
      column.type === 'date' ||
      column.type === 'datetime');
  const showFacets = column.filterable && column.facetable;

  useEffect(() => {
    setPosition(computePopoverPosition(anchorRect));
  }, [anchorRect]);

  // Reposition or close popover on window resize and horizontal table scroll
  useEffect(() => {
    let lastScrollLeft = scrollContainer?.scrollLeft ?? 0;

    const updateOrClose = () => {
      if (!anchorEl || !anchorEl.isConnected) {
        onClose();
        return;
      }
      const rect = anchorEl.getBoundingClientRect();
      if (scrollContainer) {
        const containerRect = scrollContainer.getBoundingClientRect();
        if (rect.right <= containerRect.left + 8 || rect.left >= containerRect.right - 8) {
          onClose();
          return;
        }
      }
      if (rect.width === 0 && rect.height === 0) {
        onClose();
        return;
      }
      setPosition(computePopoverPosition(rect));
    };

    const onResize = () => updateOrClose();
    const onScroll = () => {
      if (!scrollContainer) return;
      const currentScrollLeft = scrollContainer.scrollLeft;
      if (currentScrollLeft === lastScrollLeft) return;
      lastScrollLeft = currentScrollLeft;
      updateOrClose();
    };

    window.addEventListener('resize', onResize);
    scrollContainer?.addEventListener('scroll', onScroll, { passive: true });
    return () => {
      window.removeEventListener('resize', onResize);
      scrollContainer?.removeEventListener('scroll', onScroll);
    };
  }, [anchorEl, scrollContainer, onClose]);

  useEffect(() => {
    if (column.filterable) {
      searchInputRef.current?.focus();
    } else {
      firstSortBtnRef.current?.focus();
    }
    return () => {
      loadMoreAbortRef.current?.abort();
      loadMoreAbortRef.current = null;
    };
  }, [column.filterable]);

  // Dismiss on Escape or click outside (ignoring anchorEl so header click toggles cleanly)
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.preventDefault();
        onClose({ restoreFocus: true });
      }
    };
    const onMouseDown = (e: MouseEvent) => {
      const target = e.target as Node | null;
      if (!target) return;
      if (popoverRef.current?.contains(target)) return;
      if (anchorEl?.contains(target)) return;
      onClose();
    };
    window.addEventListener('keydown', onKeyDown);
    window.addEventListener('mousedown', onMouseDown);
    return () => {
      window.removeEventListener('keydown', onKeyDown);
      window.removeEventListener('mousedown', onMouseDown);
    };
  }, [anchorEl, onClose]);

  // Debounce server facet search when user types
  useEffect(() => {
    if (!showFacets) return;
    if (facetSearch === containsText) return;
    const t = window.setTimeout(() => setFacetSearch(containsText), 200);
    return () => window.clearTimeout(t);
  }, [containsText, facetSearch, showFacets]);

  const effectiveFacetSearch = showFacets ? facetSearch.trim() : '';

  // Fetch server-side mutual facets
  useEffect(() => {
    if (!showFacets && !supportsRange) return;
    const version = ++queryVersionRef.current;
    loadMoreAbortRef.current?.abort();
    loadMoreAbortRef.current = null;
    nextFacetOffsetRef.current = 0;
    setLoadingMoreFacets(false);
    setLoadMoreError(null);

    const controller = new AbortController();
    setLoadingFacets(true);
    setFacetError(null);

    fetchColumnFacets(
      blockId,
      column.key,
      {
        view: activeView,
        global_search: globalSearch || undefined,
        filters: allFilters,
        custom_filters: customFilters,
        facet_search: effectiveFacetSearch || undefined,
        offset: 0,
        limit: FACET_PAGE_SIZE,
      },
      controller.signal,
    )
      .then((res) => {
        if (controller.signal.aborted || version !== queryVersionRef.current) return;
        nextFacetOffsetRef.current = res.offset + res.items.length;
        setItems(res.items);
        setBounds(res.bounds);
        setHasMore(res.has_more);
        setDistinctTotal(res.distinct_total);
      })
      .catch((err: unknown) => {
        if (controller.signal.aborted || version !== queryVersionRef.current) return;
        setFacetError(err instanceof Error ? err.message : 'Ошибка загрузки значений');
      })
      .finally(() => {
        if (!controller.signal.aborted && version === queryVersionRef.current) {
          setLoadingFacets(false);
        }
      });

    return () => {
      controller.abort();
      loadMoreAbortRef.current?.abort();
      loadMoreAbortRef.current = null;
    };
  }, [
    blockId,
    activeView,
    column.key,
    showFacets,
    supportsRange,
    globalSearch,
    allFilters,
    customFilters,
    effectiveFacetSearch,
  ]);

  const handleLoadMoreFacets = () => {
    if (!showFacets || loadingFacets || loadingMoreFacets || !hasMore) return;
    loadMoreAbortRef.current?.abort();
    const controller = new AbortController();
    loadMoreAbortRef.current = controller;
    const expectedVersion = queryVersionRef.current;

    setLoadingMoreFacets(true);
    setLoadMoreError(null);
    fetchColumnFacets(
      blockId,
      column.key,
      {
        view: activeView,
        global_search: globalSearch || undefined,
        filters: allFilters,
        custom_filters: customFilters,
        facet_search: effectiveFacetSearch || undefined,
        offset: nextFacetOffsetRef.current,
        limit: FACET_PAGE_SIZE,
      },
      controller.signal,
    )
      .then((res) => {
        if (controller.signal.aborted || expectedVersion !== queryVersionRef.current) return;
        nextFacetOffsetRef.current = res.offset + res.items.length;
        setItems((prev) => {
          const seen = new Set(prev.map((i) => (i.is_null ? '__NULL__' : `v:${i.value ?? ''}`)));
          const appended = res.items.filter(
            (i) => !seen.has(i.is_null ? '__NULL__' : `v:${i.value ?? ''}`),
          );
          return appended.length > 0 ? [...prev, ...appended] : prev;
        });
        setHasMore(res.has_more);
        setDistinctTotal(res.distinct_total);
      })
      .catch((err: unknown) => {
        if (controller.signal.aborted || expectedVersion !== queryVersionRef.current) return;
        setLoadMoreError(err instanceof Error ? err.message : 'Ошибка догрузки значений');
      })
      .finally(() => {
        if (loadMoreAbortRef.current === controller) {
          loadMoreAbortRef.current = null;
          setLoadingMoreFacets(false);
        }
      });
  };

  const toggleValue = (item: FacetItem) => {
    if (item.is_null) {
      setIncludeNull((prev) => !prev);
      return;
    }
    const val = item.value ?? '';
    setSelectedValues((prev) => {
      const next = new Set(prev);
      if (next.has(val)) {
        next.delete(val);
      } else {
        next.add(val);
      }
      return next;
    });
  };

  const commitFilter = (useContainsFromInput: boolean) => {
    const nextFilter: ColumnFilter = {};
    const trimmed = containsText.trim();
    if (useContainsFromInput && trimmed) {
      nextFilter.contains = trimmed;
    } else if (selectedValues.size === 0 && !includeNull && trimmed) {
      // If user typed a search string and pressed Apply without ticking individual checkboxes,
      // treat it as a server-side substring filter on this column.
      nextFilter.contains = trimmed;
    }
    if (selectedValues.size > 0) {
      nextFilter.values = Array.from(selectedValues);
    }
    if (includeNull) {
      nextFilter.include_null = true;
    }
    if (minVal.trim()) {
      nextFilter.min_value = minVal.trim();
    }
    if (maxVal.trim()) {
      nextFilter.max_value = maxVal.trim();
    }

    const isEmpty =
      !nextFilter.contains &&
      !nextFilter.values?.length &&
      !nextFilter.include_null &&
      !nextFilter.min_value &&
      !nextFilter.max_value;

    onApplyFilter(isEmpty ? null : nextFilter);
    onClose({ restoreFocus: true });
  };

  const handleReset = () => {
    onApplyFilter(null);
    onClose({ restoreFocus: true });
  };

  // Ensure previously selected values not in the current top page remain visible and uncheckable
  const missingSelectedValues = useMemo(() => {
    const present = new Set(items.filter((i) => !i.is_null).map((i) => i.value ?? ''));
    return Array.from(selectedValues).filter((v) => !present.has(v));
  }, [items, selectedValues]);

  const isSortAsc = currentSort?.column === column.key && currentSort.direction === 'asc';
  const isSortDesc = currentSort?.column === column.key && currentSort.direction === 'desc';

  return createPortal(
    <div
      ref={popoverRef}
      className="oss-popover"
      style={{
        left: position.left,
        top: position.top,
        bottom: position.bottom,
        width: position.width,
        maxHeight: position.maxHeight,
      }}
      role="dialog"
      aria-label={
        column.filterable ? `Фильтр столбца ${column.label}` : `Сортировка столбца ${column.label}`
      }
    >
      <div className="oss-popover-header">
        <span className="oss-popover-title">{column.label}</span>
        <button
          type="button"
          className="oss-popover-close"
          onClick={() => onClose({ restoreFocus: true })}
          aria-label="Закрыть"
        >
          ×
        </button>
      </div>

      {column.sortable && (
        <div className="oss-popover-sort">
          <button
            ref={firstSortBtnRef}
            type="button"
            className={`oss-sort-btn ${isSortAsc ? 'is-active' : ''}`}
            onClick={() => {
              onChangeSort(isSortAsc ? null : { column: column.key, direction: 'asc' });
              onClose({ restoreFocus: true });
            }}
          >
            ↑ По возр.
          </button>
          <button
            type="button"
            className={`oss-sort-btn ${isSortDesc ? 'is-active' : ''}`}
            onClick={() => {
              onChangeSort(isSortDesc ? null : { column: column.key, direction: 'desc' });
              onClose({ restoreFocus: true });
            }}
          >
            ↓ По убыв.
          </button>
        </div>
      )}

      {column.filterable && (
        <div className="oss-popover-section">
          <input
            ref={searchInputRef}
            type="text"
            className="oss-popover-input"
            value={containsText}
            onChange={(e) => setContainsText(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter') {
                e.preventDefault();
                commitFilter(true);
              }
            }}
            placeholder="Поиск / подстрока (Enter)..."
          />
          {containsText.trim() && selectedValues.size > 0 && (
            <button
              type="button"
              className="oss-popover-subaction"
              onClick={() => commitFilter(true)}
            >
              Фильтр по подстроке «{containsText.trim()}»
            </button>
          )}
        </div>
      )}

      {supportsRange && (
        <div className="oss-popover-range">
          <input
            type={column.type === 'date' ? 'date' : 'text'}
            className="oss-popover-input"
            value={minVal}
            onChange={(e) => setMinVal(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter') {
                e.preventDefault();
                commitFilter(false);
              }
            }}
            placeholder={
              bounds?.min != null
                ? `От ${formatFacetValue(String(bounds.min), column.type)}`
                : 'От'
            }
            aria-label="Минимальное значение"
          />
          <span className="oss-range-dash">–</span>
          <input
            type={column.type === 'date' ? 'date' : 'text'}
            className="oss-popover-input"
            value={maxVal}
            onChange={(e) => setMaxVal(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter') {
                e.preventDefault();
                commitFilter(false);
              }
            }}
            placeholder={
              bounds?.max != null
                ? `До ${formatFacetValue(String(bounds.max), column.type)}`
                : 'До'
            }
            aria-label="Максимальное значение"
          />
        </div>
      )}

      {showFacets && (
        <div className="oss-popover-facets">
          <div className="oss-facets-meta">
            <span>Значения ({countFmt.format(distinctTotal)})</span>
            {(selectedValues.size > 0 || includeNull) && (
              <button
                type="button"
                className="oss-link-btn"
                onClick={() => {
                  setSelectedValues(new Set());
                  setIncludeNull(false);
                }}
              >
                Снять выбор
              </button>
            )}
          </div>

          <div className="oss-facets-list">
            {loadingFacets ? (
              <div className="oss-facets-state">Загрузка...</div>
            ) : facetError ? (
              <div className="oss-facets-state is-error">{facetError}</div>
            ) : items.length === 0 && missingSelectedValues.length === 0 ? (
              <div className="oss-facets-state">Нет совпадений</div>
            ) : (
              <>
                {missingSelectedValues.map((val) => {
                  const label = formatFacetValue(val, column.type, column.format);
                  return (
                    <label key={`sel:${val}`} className="oss-facet-row is-checked">
                      <input
                        type="checkbox"
                        checked
                        onChange={() =>
                          setSelectedValues((prev) => {
                            const next = new Set(prev);
                            next.delete(val);
                            return next;
                          })
                        }
                      />
                      <span className="oss-facet-label" title={label}>
                        {label}
                      </span>
                      <span className="oss-facet-count">0</span>
                    </label>
                  );
                })}
                {items.map((item) => {
                  const key = item.is_null ? '__NULL__' : `v:${item.value}`;
                  const checked = item.is_null
                    ? includeNull
                    : selectedValues.has(item.value ?? '');
                  const label = item.is_null
                    ? '(Пусто)'
                    : formatFacetValue(item.value ?? '', column.type, column.format);
                  return (
                    <label
                      key={key}
                      className={`oss-facet-row ${checked ? 'is-checked' : ''} ${item.is_null ? 'is-null' : ''}`}
                    >
                      <input
                        type="checkbox"
                        checked={checked}
                        onChange={() => toggleValue(item)}
                      />
                      <span className="oss-facet-label" title={label}>
                        {label}
                      </span>
                      <span className="oss-facet-count">{countFmt.format(item.count)}</span>
                    </label>
                  );
                })}
                {loadMoreError && (
                  <div className="oss-facets-state is-error">{loadMoreError}</div>
                )}
                {hasMore && (
                  <button
                    type="button"
                    className="oss-facet-more"
                    disabled={loadingMoreFacets}
                    onClick={handleLoadMoreFacets}
                  >
                    {loadingMoreFacets ? 'Загрузка...' : 'Загрузить ещё...'}
                  </button>
                )}
              </>
            )}
          </div>
        </div>
      )}

      {column.filterable && (
        <div className="oss-popover-footer">
          <button type="button" className="oss-btn" onClick={handleReset}>
            Сбросить
          </button>
          <button type="button" className="oss-btn oss-btn-primary" onClick={() => commitFilter(false)}>
            Применить
          </button>
        </div>
      )}
    </div>,
    document.body,
  );
};
