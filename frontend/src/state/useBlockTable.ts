import { useCallback, useEffect, useRef, useState } from 'react';
import {
  ApiError,
  executeBlockAction,
  exportBlockXlsx,
  fetchBlockMeta,
  fetchBlockRows,
} from '../api/client';
import { subscribeBlockEvents, type SseConnectionState } from '../api/sse';
import type {
  BlockMeta,
  ColumnFilter,
  CustomFilterMap,
  FilterMap,
  RowRecord,
  SortSpec,
  SyncStatus,
  ToolbarOption,
} from '../api/types';

const FALLBACK_POLL_MS = 30_000;
const SSE_COALESCE_MS = 350;
const ACTION_HOLD_MS = 4_000;
export const MAX_SILENT_REFRESH_ROWS = 1000;
const EMPTY_FILTERS: FilterMap = {};
const EMPTY_CUSTOM_FILTERS: CustomFilterMap = {};

export function shouldDeferAutoRefresh(params: {
  autoUpdateEnabled: boolean;
  interactionLocked: boolean;
  documentHidden: boolean;
  hasTableSelection: boolean;
  loadedRowCount: number;
}): boolean {
  return (
    !params.autoUpdateEnabled ||
    params.interactionLocked ||
    params.documentHidden ||
    params.hasTableSelection ||
    params.loadedRowCount > MAX_SILENT_REFRESH_ROWS
  );
}

export function shouldHoldRunningAction(mode: string | undefined, actionId: string): boolean {
  return mode === 'worker' || mode === 'async' || actionId === 'sync_now';
}

export function isFilterActive(filter: ColumnFilter | undefined): boolean {
  if (!filter) return false;
  return Boolean(
    (filter.contains && filter.contains.trim() !== '') ||
      (filter.values && filter.values.length > 0) ||
      filter.include_null ||
      (filter.min_value && filter.min_value.trim() !== '') ||
      (filter.max_value && filter.max_value.trim() !== ''),
  );
}

function hasTextSelectionInsideTable(): boolean {
  const sel = window.getSelection();
  if (!sel || sel.isCollapsed || !sel.toString().trim()) return false;
  const anchor = sel.anchorNode;
  if (!anchor) return false;
  const el = anchor.nodeType === Node.ELEMENT_NODE ? (anchor as Element) : anchor.parentElement;
  return Boolean(el?.closest('.oss-table-viewport'));
}

export interface UseBlockTableResult {
  meta: BlockMeta | null;
  activeView: string | null;
  rows: RowRecord[];
  filteredTotal: number;
  tableTotal: number;
  toolbarBadges: Record<string, number>;
  toolbarOptions: Record<string, ToolbarOption[]>;
  hasMore: boolean;
  loading: boolean;
  loadingMore: boolean;
  refreshing: boolean;
  error: string | null;
  globalSearch: string;
  appliedGlobalSearch: string;
  filters: FilterMap;
  customFilters: CustomFilterMap;
  sort: SortSpec | null;
  autoUpdateEnabled: boolean;
  pendingUpdate: boolean;
  sseState: SseConnectionState;
  syncStatus: SyncStatus;
  lastSyncedAt: string | null;
  lastError: string | null;
  dataVersion: number;
  runningActionId: string | null;
  exportingXlsx: boolean;
  setGlobalSearch: (value: string) => void;
  setColumnFilter: (columnKey: string, filter: ColumnFilter | null) => void;
  setCustomFilter: (controlId: string, value: string) => void;
  clearAllFilters: () => void;
  setSort: (sort: SortSpec | null) => void;
  setActiveView: (viewId: string) => void;
  loadMore: () => void;
  manualRefresh: () => void;
  toggleAutoUpdate: () => void;
  setInteractionLocked: (locked: boolean) => void;
  runAction: (actionId: string, payload?: Record<string, unknown>) => Promise<void>;
  exportXlsx: () => Promise<void>;
}

export interface UseBlockTableOptions {
  requestedView?: string | null;
  skipRowFetches?: boolean;
  onBlockStateHint?: (
    blockId: string,
    syncStatus: SyncStatus,
    lastSyncedAt: string | null,
    lastError: string | null,
  ) => void;
  onInvalidView?: () => void;
}

export function useBlockTable(
  blockId: string | null,
  options?: UseBlockTableOptions,
): UseBlockTableResult {
  const [metaState, setMetaState] = useState<{ key: string; meta: BlockMeta } | null>(null);
  const [metaLoadToken, setMetaLoadToken] = useState(0);
  const [viewSelection, setViewSelection] = useState<{ blockId: string; viewId: string } | null>(
    null,
  );
  const internalRequestedView =
    blockId && viewSelection && viewSelection.blockId === blockId ? viewSelection.viewId : null;
  const requestedView =
    options?.requestedView !== undefined ? options.requestedView : internalRequestedView;
  const metaRequestKey = blockId ? `${blockId}::${requestedView ?? '__default__'}` : '';
  const meta = metaState && metaState.key === metaRequestKey ? metaState.meta : null;
  const [rows, setRows] = useState<RowRecord[]>([]);
  const [filteredTotal, setFilteredTotal] = useState(0);
  const [tableTotal, setTableTotal] = useState(0);
  const [toolbarBadges, setToolbarBadges] = useState<Record<string, number>>({});
  const [toolbarOptions, setToolbarOptions] = useState<Record<string, ToolbarOption[]>>({});
  const [hasMore, setHasMore] = useState(false);
  const [loading, setLoading] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const [globalSearch, setGlobalSearchState] = useState('');
  const [debouncedSearch, setDebouncedSearch] = useState('');
  const [appliedGlobalSearch, setAppliedGlobalSearch] = useState('');
  const [filters, setFilters] = useState<FilterMap>(EMPTY_FILTERS);
  const [customFilters, setCustomFilters] = useState<CustomFilterMap>(EMPTY_CUSTOM_FILTERS);
  const [debouncedCustomFilters, setDebouncedCustomFilters] =
    useState<CustomFilterMap>(EMPTY_CUSTOM_FILTERS);
  const [sort, setSort] = useState<SortSpec | null>(null);

  const [autoUpdateEnabled, setAutoUpdateEnabled] = useState(true);
  const [pendingUpdate, setPendingUpdate] = useState(false);
  const [sseState, setSseState] = useState<SseConnectionState>('connecting');
  const [syncStatus, setSyncStatus] = useState<SyncStatus>('idle');
  const [lastSyncedAt, setLastSyncedAt] = useState<string | null>(null);
  const [lastError, setLastError] = useState<string | null>(null);
  const [dataVersion, setDataVersion] = useState(0);
  const [runningActionId, setRunningActionId] = useState<string | null>(null);
  const [exportingXlsx, setExportingXlsx] = useState(false);

  const requestSeqRef = useRef(0);
  const activeAbortRef = useRef<AbortController | null>(null);
  const loadMoreAbortRef = useRef<AbortController | null>(null);
  const exportAbortRef = useRef<AbortController | null>(null);
  const loadingMoreRef = useRef(false);
  const loadedCountRef = useRef(0);
  const interactionLockedRef = useRef(false);
  const pendingUpdateRef = useRef(false);
  const autoUpdateRef = useRef(true);
  const pageSizeRef = useRef(100);
  const coalesceTimerRef = useRef<number | null>(null);
  const actionHoldTimerRef = useRef<number | null>(null);
  const metaRef = useRef<BlockMeta | null>(null);
  const customFiltersStateRef = useRef<CustomFilterMap>(EMPTY_CUSTOM_FILTERS);
  const lastSyncedAtRef = useRef<string | null>(null);
  const lastErrorRef = useRef<string | null>(null);
  const skipRowFetches = Boolean(options?.skipRowFetches);
  const skipRowFetchesRef = useRef(skipRowFetches);
  skipRowFetchesRef.current = skipRowFetches;
  const onBlockStateHintRef = useRef(options?.onBlockStateHint);
  const onInvalidViewRef = useRef(options?.onInvalidView);
  onBlockStateHintRef.current = options?.onBlockStateHint;
  onInvalidViewRef.current = options?.onInvalidView;
  metaRef.current = meta;
  loadedCountRef.current = rows.length;
  customFiltersStateRef.current = customFilters;
  lastSyncedAtRef.current = lastSyncedAt;
  lastErrorRef.current = lastError;

  const clearActionHold = useCallback(() => {
    if (actionHoldTimerRef.current !== null) {
      window.clearTimeout(actionHoldTimerRef.current);
      actionHoldTimerRef.current = null;
    }
  }, []);

  // Mirror query parameters synchronously during render so callbacks never read stale params
  const queryParamsRef = useRef({
    globalSearch: '',
    filters: {} as FilterMap,
    customFilters: {} as CustomFilterMap,
    sort: null as SortSpec | null,
  });
  queryParamsRef.current = {
    globalSearch: debouncedSearch,
    filters,
    customFilters: debouncedCustomFilters,
    sort,
  };

  useEffect(() => {
    autoUpdateRef.current = autoUpdateEnabled;
  }, [autoUpdateEnabled]);

  useEffect(() => {
    if (debouncedSearch === globalSearch) return;
    const timer = window.setTimeout(() => {
      setDebouncedSearch(globalSearch);
    }, 220);
    return () => window.clearTimeout(timer);
  }, [globalSearch, debouncedSearch]);

  useEffect(() => {
    if (debouncedCustomFilters === customFilters) return;
    const timer = window.setTimeout(() => {
      setDebouncedCustomFilters(customFilters);
    }, 160);
    return () => window.clearTimeout(timer);
  }, [customFilters, debouncedCustomFilters]);

  // Abort any in-flight requests and clear timers on unmount
  useEffect(() => {
    return () => {
      activeAbortRef.current?.abort();
      loadMoreAbortRef.current?.abort();
      exportAbortRef.current?.abort();
      clearActionHold();
    };
  }, [clearActionHold]);

  // Reset table state and load metadata when switching blocks or logical views
  useEffect(() => {
    activeAbortRef.current?.abort();
    loadMoreAbortRef.current?.abort();
    exportAbortRef.current?.abort();
    clearActionHold();
    setRunningActionId(null);
    loadingMoreRef.current = false;
    setLoadingMore(false);
    setExportingXlsx(false);
    if (coalesceTimerRef.current !== null) {
      window.clearTimeout(coalesceTimerRef.current);
      coalesceTimerRef.current = null;
    }

    setRows([]);
    setFilteredTotal(0);
    setTableTotal(0);
    setToolbarBadges({});
    setToolbarOptions({});
    setHasMore(false);
    setError(null);
    setGlobalSearchState('');
    setDebouncedSearch('');
    setAppliedGlobalSearch('');
    setFilters(EMPTY_FILTERS);
    customFiltersStateRef.current = EMPTY_CUSTOM_FILTERS;
    setCustomFilters(EMPTY_CUSTOM_FILTERS);
    setDebouncedCustomFilters(EMPTY_CUSTOM_FILTERS);
    setSort(null);
    setLastError(null);
    lastErrorRef.current = null;
    setPendingUpdate(false);
    pendingUpdateRef.current = false;

    if (!blockId) {
      setMetaState(null);
      setLoading(false);
      return;
    }

    const targetMetaKey = `${blockId}::${requestedView ?? '__default__'}`;
    const controller = new AbortController();
    setLoading(true);
    fetchBlockMeta(blockId, controller.signal, requestedView)
      .then((m) => {
        if (controller.signal.aborted) return;
        pageSizeRef.current = m.page_size || 100;
        const initialOptions = m.toolbar_options ?? {};
        const initialScopeFilters: CustomFilterMap = {};
        for (const ctrl of m.toolbar_controls) {
          if (!ctrl.is_scope) continue;
          const opts = initialOptions[ctrl.id];
          if (opts && opts.length > 0) {
            const def = opts.find((o) => o.default) ?? opts[0];
            if (def?.value) {
              initialScopeFilters[ctrl.id] = def.value;
            }
          }
        }
        const initialCustom =
          Object.keys(initialScopeFilters).length > 0 ? initialScopeFilters : EMPTY_CUSTOM_FILTERS;
        customFiltersStateRef.current = initialCustom;
        setCustomFilters(initialCustom);
        setDebouncedCustomFilters(initialCustom);
        setToolbarOptions(initialOptions);
        metaRef.current = m;
        setMetaState({ key: targetMetaKey, meta: m });
        setMetaLoadToken((t) => t + 1);
        setSort(m.default_sort);
        setSyncStatus(m.sync_status);
        setLastSyncedAt(m.last_synced_at);
        lastSyncedAtRef.current = m.last_synced_at;
        setLastError(m.last_error);
        lastErrorRef.current = m.last_error;
        setDataVersion(m.data_version);
      })
      .catch((err: unknown) => {
        if (controller.signal.aborted) return;
        if (err instanceof ApiError && err.status === 400 && requestedView) {
          if (onInvalidViewRef.current) {
            onInvalidViewRef.current();
          } else {
            setViewSelection(null);
          }
          return;
        }
        metaRef.current = null;
        setMetaState(null);
        setError(err instanceof Error ? err.message : 'Ошибка загрузки метаданных блока');
        setLoading(false);
      });

    return () => controller.abort();
  }, [blockId, requestedView, clearActionHold]);

  const executeFetch = useCallback(
    async (mode: 'initial' | 'silent_refresh') => {
      const currentMeta = metaRef.current;
      if (!blockId || !currentMeta || currentMeta.id !== blockId) return;
      if (requestedView !== null && currentMeta.active_view !== requestedView) return;
      if (skipRowFetchesRef.current) {
        setLoading(false);
        setRefreshing(false);
        setPendingUpdate(false);
        pendingUpdateRef.current = false;
        return;
      }

      activeAbortRef.current?.abort();
      // Always cancel any in-flight loadMore so loadingMore can never stay stuck true after requestSeq increments
      loadMoreAbortRef.current?.abort();
      loadingMoreRef.current = false;
      setLoadingMore(false);

      const controller = new AbortController();
      activeAbortRef.current = controller;
      const reqId = ++requestSeqRef.current;

      const { globalSearch: gs, filters: flt, customFilters: cflt, sort: srt } = queryParamsRef.current;
      const basePage = pageSizeRef.current || 100;
      const limit =
        mode === 'silent_refresh'
          ? Math.min(Math.max(loadedCountRef.current, basePage), MAX_SILENT_REFRESH_ROWS)
          : basePage;

      if (mode === 'initial') {
        setLoading(true);
      } else {
        setRefreshing(true);
      }

      try {
        let freshMeta: BlockMeta | null = null;
        let effectiveFilters = flt;
        let effectiveSort = srt;

        if (mode === 'silent_refresh' && currentMeta.dynamic_columns) {
          freshMeta = await fetchBlockMeta(
            blockId,
            controller.signal,
            currentMeta.active_view ?? requestedView,
          ).catch(() => null);
          if (controller.signal.aborted || reqId !== requestSeqRef.current) return;

          if (freshMeta && freshMeta.id === blockId) {
            const nextMeta = freshMeta;
            const prevSig = currentMeta.columns
              .map((c) => `${c.key}:${c.label}:${c.link_template ?? ''}`)
              .join('|');
            const nextSig = nextMeta.columns
              .map((c) => `${c.key}:${c.label}:${c.link_template ?? ''}`)
              .join('|');
            if (prevSig !== nextSig) {
              metaRef.current = nextMeta;
              setMetaState((prev) =>
                prev && prev.key === metaRequestKey ? { key: prev.key, meta: nextMeta } : prev,
              );
            }

            const validColKeys = new Set(nextMeta.columns.map((c) => c.key));
            let filtersPruned = false;
            const prunedFilters: FilterMap = {};
            for (const [colKey, fltVal] of Object.entries(flt)) {
              if (validColKeys.has(colKey)) {
                prunedFilters[colKey] = fltVal;
              } else {
                filtersPruned = true;
              }
            }
            if (filtersPruned) {
              effectiveFilters = Object.keys(prunedFilters).length > 0 ? prunedFilters : EMPTY_FILTERS;
              setFilters(effectiveFilters);
            }
            if (srt && !validColKeys.has(srt.column)) {
              effectiveSort = nextMeta.default_sort;
              setSort(nextMeta.default_sort);
            }
          }
        }

        const res = await fetchBlockRows(
          blockId,
          {
            view: currentMeta.active_view ?? undefined,
            global_search: gs || undefined,
            filters: effectiveFilters,
            custom_filters: cflt,
            sort: effectiveSort,
            offset: 0,
            limit,
          },
          controller.signal,
        );
        if (controller.signal.aborted || reqId !== requestSeqRef.current) return;

        setRows(res.rows);
        setAppliedGlobalSearch(gs.trim());
        if (typeof res.filtered_total === 'number') {
          setFilteredTotal(res.filtered_total);
        }
        if (typeof res.table_total === 'number') {
          setTableTotal(res.table_total);
        }
        if (res.toolbar_badges != null) {
          setToolbarBadges(res.toolbar_badges);
        }
        if (res.toolbar_options != null) {
          setToolbarOptions(res.toolbar_options);
          const curMeta = freshMeta ?? metaRef.current;
          if (curMeta) {
            const prevCustom = customFiltersStateRef.current;
            let scopeChanged = false;
            const nextCustom: CustomFilterMap = { ...prevCustom };
            for (const ctrl of curMeta.toolbar_controls) {
              if (!ctrl.is_scope) continue;
              const opts = res.toolbar_options[ctrl.id];
              if (!opts) continue;
              const curVal = prevCustom[ctrl.id];
              if (opts.length === 0) {
                if (curVal) {
                  delete nextCustom[ctrl.id];
                  scopeChanged = true;
                }
              } else if (!curVal || !opts.some((o) => o.value === curVal)) {
                const def = opts.find((o) => o.default) ?? opts[0];
                if (def?.value && def.value !== curVal) {
                  nextCustom[ctrl.id] = def.value;
                  scopeChanged = true;
                }
              }
            }
            if (scopeChanged) {
              const finalCustom =
                Object.keys(nextCustom).length > 0 ? nextCustom : EMPTY_CUSTOM_FILTERS;
              customFiltersStateRef.current = finalCustom;
              setCustomFilters(finalCustom);
              setDebouncedCustomFilters(finalCustom);
            }
          }
        }
        setHasMore(res.has_more);
        setDataVersion(res.data_version);
        setSyncStatus(res.sync_status);
        setLastSyncedAt(res.last_synced_at);
        lastSyncedAtRef.current = res.last_synced_at;
        setLastError(res.last_error);
        lastErrorRef.current = res.last_error;
        setError(null);
        setPendingUpdate(false);
        pendingUpdateRef.current = false;
        onBlockStateHintRef.current?.(blockId, res.sync_status, res.last_synced_at, res.last_error);
      } catch (err: unknown) {
        if (controller.signal.aborted || reqId !== requestSeqRef.current) return;
        if (mode === 'initial') {
          setRows([]);
          setFilteredTotal(0);
          setHasMore(false);
        }
        setError(err instanceof Error ? err.message : 'Ошибка загрузки данных таблицы');
      } finally {
        if (reqId === requestSeqRef.current) {
          setLoading(false);
          setRefreshing(false);
        }
      }
    },
    [blockId, metaRequestKey, requestedView],
  );

  // Trigger fresh server query whenever block/view metadata loads or search/filters/sort change.
  // Depends on metaLoadToken rather than meta object identity so silent_refresh dynamic column updates
  // do not trigger a redundant full 'initial' refetch.
  useEffect(() => {
    const currentMeta = metaRef.current;
    if (!blockId || !currentMeta || currentMeta.id !== blockId) return;
    if (requestedView !== null && currentMeta.active_view !== requestedView) return;
    if (skipRowFetches) {
      setLoading(false);
      setRefreshing(false);
      return;
    }
    void executeFetch('initial');
  }, [
    blockId,
    requestedView,
    skipRowFetches,
    metaLoadToken,
    debouncedSearch,
    filters,
    debouncedCustomFilters,
    sort,
    executeFetch,
  ]);

  const executeFetchRef = useRef(executeFetch);
  executeFetchRef.current = executeFetch;

  const scheduleAutoRefresh = useCallback(() => {
    const mustDefer = () =>
      shouldDeferAutoRefresh({
        autoUpdateEnabled: autoUpdateRef.current,
        interactionLocked: interactionLockedRef.current,
        documentHidden: document.visibilityState === 'hidden',
        hasTableSelection: hasTextSelectionInsideTable(),
        loadedRowCount: loadedCountRef.current,
      });

    if (mustDefer()) {
      pendingUpdateRef.current = true;
      setPendingUpdate(true);
      return;
    }
    if (coalesceTimerRef.current !== null) {
      window.clearTimeout(coalesceTimerRef.current);
    }
    coalesceTimerRef.current = window.setTimeout(() => {
      coalesceTimerRef.current = null;
      if (mustDefer()) {
        pendingUpdateRef.current = true;
        setPendingUpdate(true);
        return;
      }
      void executeFetchRef.current('silent_refresh');
    }, SSE_COALESCE_MS);
  }, []);

  const scheduleAutoRefreshRef = useRef(scheduleAutoRefresh);
  scheduleAutoRefreshRef.current = scheduleAutoRefresh;

  // Subscribe to real-time PostgreSQL LISTEN/NOTIFY SSE stream for current block.
  // Depends ONLY on blockId so sync updates (lastSyncedAt) and view switches never tear down the stream.
  useEffect(() => {
    if (!blockId) return;

    let hadDisconnect = false;

    const unsubscribe = subscribeBlockEvents(blockId, {
      onStateChange: (nextState) => {
        setSseState(nextState);
        if (nextState === 'reconnecting') {
          hadDisconnect = true;
        } else if (nextState === 'live' && hadDisconnect) {
          hadDisconnect = false;
          scheduleAutoRefreshRef.current();
        }
      },
      onEvent: (ev) => {
        if (ev.resync) {
          scheduleAutoRefreshRef.current();
          return;
        }
        if (ev.sync_status) {
          setSyncStatus(ev.sync_status);
          if (
            ev.sync_status === 'running' ||
            ev.sync_status === 'ok' ||
            ev.sync_status === 'error'
          ) {
            clearActionHold();
            setRunningActionId(null);
          }
          const nextLastError = ev.last_error !== undefined ? ev.last_error : lastErrorRef.current;
          if (ev.last_error !== undefined) {
            setLastError(ev.last_error);
            lastErrorRef.current = ev.last_error;
          }
          const effectiveLastSynced =
            !ev.status_only && ev.sync_status === 'ok' && ev.ts ? ev.ts : lastSyncedAtRef.current;
          if (!ev.status_only && ev.sync_status === 'ok' && ev.ts) {
            setLastSyncedAt(ev.ts);
            lastSyncedAtRef.current = ev.ts;
          }
          onBlockStateHintRef.current?.(blockId, ev.sync_status, effectiveLastSynced, nextLastError);
        }
        if (ev.status_only) return;
        if (skipRowFetchesRef.current) {
          if (autoUpdateRef.current && !interactionLockedRef.current && document.visibilityState === 'visible') {
            setDataVersion((prev) => (typeof ev.version === 'number' ? ev.version : prev + 1));
          } else {
            pendingUpdateRef.current = true;
            setPendingUpdate(true);
          }
          return;
        }
        scheduleAutoRefreshRef.current();
      },
    });

    const onVisibility = () => {
      if (document.visibilityState === 'visible' && pendingUpdateRef.current && autoUpdateRef.current) {
        scheduleAutoRefreshRef.current();
      }
    };
    const onSelectionChange = () => {
      if (
        pendingUpdateRef.current &&
        autoUpdateRef.current &&
        !interactionLockedRef.current &&
        document.visibilityState === 'visible' &&
        !hasTextSelectionInsideTable()
      ) {
        scheduleAutoRefreshRef.current();
      }
    };
    document.addEventListener('visibilitychange', onVisibility);
    document.addEventListener('selectionchange', onSelectionChange);

    return () => {
      unsubscribe();
      document.removeEventListener('visibilitychange', onVisibility);
      document.removeEventListener('selectionchange', onSelectionChange);
      if (coalesceTimerRef.current !== null) {
        window.clearTimeout(coalesceTimerRef.current);
        coalesceTimerRef.current = null;
      }
    };
  }, [blockId, clearActionHold]);

  // Safety-net periodic sync ONLY when SSE is not live (connecting / reconnecting).
  // Keyed on boolean isSseLive so transitions between 'connecting' and 'reconnecting'
  // never reset the 30-second fallback interval.
  const isSseLive = sseState === 'live';
  useEffect(() => {
    if (!blockId || isSseLive) return;

    const fallbackTimer = window.setInterval(() => {
      if (loadedCountRef.current > MAX_SILENT_REFRESH_ROWS) {
        pendingUpdateRef.current = true;
        setPendingUpdate(true);
        return;
      }
      if (
        autoUpdateRef.current &&
        !interactionLockedRef.current &&
        document.visibilityState === 'visible' &&
        !hasTextSelectionInsideTable()
      ) {
        void executeFetchRef.current('silent_refresh');
      }
    }, FALLBACK_POLL_MS);

    return () => window.clearInterval(fallbackTimer);
  }, [blockId, isSseLive]);

  const loadMore = useCallback(() => {
    if (
      !blockId ||
      !meta ||
      meta.id !== blockId ||
      loading ||
      loadingMore ||
      loadingMoreRef.current ||
      !hasMore
    ) {
      return;
    }

    loadMoreAbortRef.current?.abort();
    const controller = new AbortController();
    loadMoreAbortRef.current = controller;
    const expectedSeq = requestSeqRef.current;

    const { globalSearch: gs, filters: flt, customFilters: cflt, sort: srt } = queryParamsRef.current;
    const offset = loadedCountRef.current;
    const limit = pageSizeRef.current || 100;

    loadingMoreRef.current = true;
    setLoadingMore(true);
    fetchBlockRows(
      blockId,
      {
        view: meta.active_view ?? undefined,
        global_search: gs || undefined,
        filters: flt,
        custom_filters: cflt,
        sort: srt,
        offset,
        limit,
        include_totals: false,
      },
      controller.signal,
    )
      .then((res) => {
        if (controller.signal.aborted || expectedSeq !== requestSeqRef.current) return;
        const pk = res.pk_column;
        setRows((prev) => {
          const seen = new Set<string>();
          for (const r of prev) {
            const pkVal = r[pk];
            if (pkVal !== null && pkVal !== undefined && pkVal !== '') {
              seen.add(String(pkVal));
            }
          }
          const appended = res.rows.filter((r) => {
            const pkVal = r[pk];
            if (pkVal === null || pkVal === undefined || pkVal === '') return true;
            const key = String(pkVal);
            if (seen.has(key)) return false;
            seen.add(key);
            return true;
          });
          return appended.length > 0 ? [...prev, ...appended] : prev;
        });
        if (typeof res.filtered_total === 'number') {
          setFilteredTotal(res.filtered_total);
        }
        if (typeof res.table_total === 'number') {
          setTableTotal(res.table_total);
        }
        if (res.toolbar_badges != null) {
          setToolbarBadges(res.toolbar_badges);
        }
        if (res.toolbar_options != null) {
          setToolbarOptions(res.toolbar_options);
        }
        setHasMore(res.has_more);
      })
      .catch((err: unknown) => {
        if (controller.signal.aborted) return;
        setError(err instanceof Error ? err.message : 'Ошибка догрузки строк');
      })
      .finally(() => {
        if (loadMoreAbortRef.current === controller) {
          loadingMoreRef.current = false;
          setLoadingMore(false);
        }
      });
  }, [blockId, meta, loading, loadingMore, hasMore]);

  const setColumnFilter = useCallback((columnKey: string, filter: ColumnFilter | null) => {
    setFilters((prev) => {
      const next = { ...prev };
      if (!filter || !isFilterActive(filter)) {
        delete next[columnKey];
      } else {
        next[columnKey] = filter;
      }
      return next;
    });
  }, []);

  const setCustomFilter = useCallback((controlId: string, value: string) => {
    const ctrl = metaRef.current?.toolbar_controls.find((c) => c.id === controlId);
    const immediate =
      ctrl?.kind === 'checkbox_toggle' ||
      ctrl?.kind === 'month_select' ||
      ctrl?.kind === 'select';
    const prev = customFiltersStateRef.current;
    const draft = { ...prev };
    if (!value) {
      delete draft[controlId];
    } else {
      draft[controlId] = value;
    }
    const next = Object.keys(draft).length === 0 ? EMPTY_CUSTOM_FILTERS : draft;
    customFiltersStateRef.current = next;
    setCustomFilters(next);
    if (immediate) {
      setDebouncedCustomFilters(next);
    }
  }, []);

  const clearAllFilters = useCallback(() => {
    setGlobalSearchState('');
    setDebouncedSearch('');
    setAppliedGlobalSearch('');
    setFilters(EMPTY_FILTERS);
    const scopeOnly: CustomFilterMap = {};
    const prev = customFiltersStateRef.current;
    for (const ctrl of metaRef.current?.toolbar_controls ?? []) {
      if (ctrl.is_scope && prev[ctrl.id]) {
        scopeOnly[ctrl.id] = prev[ctrl.id];
      }
    }
    const next = Object.keys(scopeOnly).length > 0 ? scopeOnly : EMPTY_CUSTOM_FILTERS;
    customFiltersStateRef.current = next;
    setCustomFilters(next);
    setDebouncedCustomFilters(next);
  }, []);

  const setInteractionLocked = useCallback(
    (locked: boolean) => {
      interactionLockedRef.current = locked;
      if (!locked && pendingUpdateRef.current && autoUpdateRef.current) {
        scheduleAutoRefresh();
      }
    },
    [scheduleAutoRefresh],
  );

  const toggleAutoUpdate = useCallback(() => {
    const next = !autoUpdateRef.current;
    autoUpdateRef.current = next;
    setAutoUpdateEnabled(next);
    if (!next) {
      if (coalesceTimerRef.current !== null) {
        window.clearTimeout(coalesceTimerRef.current);
        coalesceTimerRef.current = null;
      }
      return;
    }
    if (
      pendingUpdateRef.current &&
      !interactionLockedRef.current &&
      loadedCountRef.current <= MAX_SILENT_REFRESH_ROWS
    ) {
      void executeFetchRef.current('silent_refresh');
    }
  }, []);

  const manualRefresh = useCallback(() => {
    void executeFetch('silent_refresh');
  }, [executeFetch]);

  const runAction = useCallback(
    async (actionId: string, payload?: Record<string, unknown>) => {
      if (!blockId) return;
      clearActionHold();
      setRunningActionId(actionId);
      try {
        const res = await executeBlockAction(blockId, actionId, payload);
        if (shouldHoldRunningAction(res.mode, actionId)) {
          actionHoldTimerRef.current = window.setTimeout(() => {
            actionHoldTimerRef.current = null;
            setRunningActionId((curr) => (curr === actionId ? null : curr));
          }, ACTION_HOLD_MS);
        } else {
          setRunningActionId(null);
        }
      } catch (err: unknown) {
        clearActionHold();
        setRunningActionId(null);
        setError(err instanceof Error ? err.message : 'Ошибка выполнения действия');
      }
    },
    [blockId, clearActionHold],
  );

  const exportXlsx = useCallback(async () => {
    if (!blockId || !meta || meta.id !== blockId || exportingXlsx) return;
    exportAbortRef.current?.abort();
    const controller = new AbortController();
    exportAbortRef.current = controller;
    setExportingXlsx(true);
    setError(null);
    try {
      const { globalSearch: gs, filters: flt, customFilters: cflt, sort: srt } = queryParamsRef.current;
      await exportBlockXlsx(
        blockId,
        {
          view: meta.active_view ?? undefined,
          global_search: gs || undefined,
          filters: flt,
          custom_filters: cflt,
          sort: srt,
        },
        controller.signal,
      );
    } catch (err: unknown) {
      if (controller.signal.aborted) return;
      setError(err instanceof Error ? err.message : 'Ошибка экспорта в XLSX');
    } finally {
      if (exportAbortRef.current === controller) {
        setExportingXlsx(false);
      }
    }
  }, [blockId, meta, exportingXlsx]);

  const setActiveView = useCallback(
    (viewId: string) => {
      if (!blockId) return;
      setViewSelection(viewId ? { blockId, viewId } : null);
    },
    [blockId],
  );

  return {
    meta,
    activeView: meta?.active_view ?? requestedView,
    rows,
    filteredTotal,
    tableTotal,
    toolbarBadges,
    toolbarOptions,
    hasMore,
    loading,
    loadingMore,
    refreshing,
    error,
    globalSearch,
    appliedGlobalSearch,
    filters,
    customFilters,
    sort,
    autoUpdateEnabled,
    pendingUpdate,
    sseState,
    syncStatus,
    lastSyncedAt,
    lastError,
    dataVersion,
    runningActionId,
    exportingXlsx,
    setGlobalSearch: setGlobalSearchState,
    setColumnFilter,
    setCustomFilter,
    clearAllFilters,
    setSort,
    setActiveView,
    loadMore,
    manualRefresh,
    toggleAutoUpdate,
    setInteractionLocked,
    runAction,
    exportXlsx,
  };
}
