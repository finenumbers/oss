import React, { useCallback, useEffect, useRef, useState } from 'react';
import {
  fetchAuthStatus,
  fetchBlocks,
  fetchHealth,
  logoutAccount,
  setUnauthorizedHandler,
} from './api/client';
import { subscribeAllBlockEvents } from './api/sse';
import type { ActionSpec, BlockGroupSummary, BlockSummary, ColumnSpec, RowRecord, SyncStatus } from './api/types';
import { AuthScreen } from './components/AuthScreen';
import { BlockSettingsModal } from './components/BlockSettingsModal';
import { ChangePasswordModal } from './components/ChangePasswordModal';
import { DataTable } from './components/DataTable';
import { EmptyWorkspace } from './components/EmptyWorkspace';
import { ImportXlsxModal } from './components/ImportXlsxModal';
import {
  RtuStatusToggleModal,
  formatRtuDisplayNumber,
  type RtuStatusToggleTarget,
} from './components/RtuStatusToggleModal';
import { Sidebar } from './components/Sidebar';
import { SmgAntifraudModal, type SmgAntifraudTarget } from './components/SmgAntifraudModal';
import {
  SmgParkingPacketModal,
  type SmgParkingPacketTarget,
} from './components/SmgParkingPacketModal';
import { SmgSyslogArchivesView } from './components/SmgSyslogArchivesView';
import { Toolbar } from './components/Toolbar';
import { useBlockTable } from './state/useBlockTable';
import { formatBlockHash, parseLocationHash } from './utils/urlHash';

const SIDEBAR_STORAGE_KEY = 'oss_sidebar_collapsed';

type AuthPhase = 'checking' | 'setup' | 'login' | 'authenticated';

export const App: React.FC = () => {
  const [authPhase, setAuthPhase] = useState<AuthPhase>('checking');
  const [authUser, setAuthUser] = useState<string | null>(null);
  const [setupTokenRequired, setSetupTokenRequired] = useState(false);
  const [authCheckError, setAuthCheckError] = useState<string | null>(null);
  const [authCheckNonce, setAuthCheckNonce] = useState(0);
  const [passwordModalOpen, setPasswordModalOpen] = useState(false);
  const [importModalOpen, setImportModalOpen] = useState(false);
  const [rtuToggleTarget, setRtuToggleTarget] = useState<RtuStatusToggleTarget | null>(null);
  const [antifraudTarget, setAntifraudTarget] = useState<SmgAntifraudTarget | null>(null);
  const [parkingPacketTarget, setParkingPacketTarget] = useState<SmgParkingPacketTarget | null>(null);
  const [syslogArchiveRefreshNonce, setSyslogArchiveRefreshNonce] = useState(0);
  const pendingSyslogEventScopeRef = useRef<{ nodeKey: string; slotLocalStart: string } | null>(null);
  const [popoverLocked, setPopoverLocked] = useState(false);

  const [blocks, setBlocks] = useState<BlockSummary[]>([]);
  const [groups, setGroups] = useState<BlockGroupSummary[]>([]);
  const blocksRef = useRef<BlockSummary[]>(blocks);
  const groupsRef = useRef<BlockGroupSummary[]>(groups);
  blocksRef.current = blocks;
  groupsRef.current = groups;
  const [activeBlockId, setActiveBlockId] = useState<string | null>(null);
  const [activeViewId, setActiveViewId] = useState<string | null>(null);
  const [settingsModalGroupId, setSettingsModalGroupId] = useState<string | null>(null);
  const [apiHealthy, setApiHealthy] = useState<boolean | null>(null);
  const [bootError, setBootError] = useState<string | null>(null);
  const [sidebarCollapsed, setSidebarCollapsed] = useState<boolean>(() => {
    try {
      return window.localStorage.getItem(SIDEBAR_STORAGE_KEY) === '1';
    } catch {
      return false;
    }
  });

  const resetSessionState = useCallback((nextPhase: 'login' | 'setup') => {
    setAuthUser(null);
    setPasswordModalOpen(false);
    setImportModalOpen(false);
    setRtuToggleTarget(null);
    setAntifraudTarget(null);
    setParkingPacketTarget(null);
    setSettingsModalGroupId(null);
    setActiveBlockId(null);
    setActiveViewId(null);
    setBlocks([]);
    setGroups([]);
    setBootError(null);
    setAuthPhase(nextPhase);
  }, []);

  useEffect(() => {
    setUnauthorizedHandler(() => {
      resetSessionState('login');
    });
    return () => setUnauthorizedHandler(null);
  }, [resetSessionState]);

  useEffect(() => {
    const controller = new AbortController();
    setAuthCheckError(null);
    fetchAuthStatus(controller.signal)
      .then((status) => {
        if (controller.signal.aborted) return;
        if (status.needs_setup) {
          setAuthUser(null);
          setSetupTokenRequired(Boolean(status.setup_token_required));
          setAuthPhase('setup');
        } else if (status.authenticated && status.username) {
          setAuthUser(status.username);
          setSetupTokenRequired(false);
          setAuthPhase('authenticated');
        } else {
          setAuthUser(null);
          setSetupTokenRequired(false);
          setAuthPhase('login');
        }
      })
      .catch((err: unknown) => {
        if (controller.signal.aborted) return;
        setAuthCheckError(
          err instanceof Error ? err.message : 'Не удалось проверить статус авторизации',
        );
      });
    return () => controller.abort();
  }, [authCheckNonce]);

  useEffect(() => {
    if (authPhase !== 'authenticated') {
      return;
    }
    const controller = new AbortController();
    Promise.all([fetchHealth(controller.signal), fetchBlocks(controller.signal)])
      .then(([, catalog]) => {
        if (controller.signal.aborted) return;
        const list = catalog.blocks;
        const groupList = catalog.groups;
        setApiHealthy(true);
        setBlocks(list);
        setGroups(groupList);
        setBootError(null);
        const parsed = parseLocationHash(window.location.hash);
        if (parsed.kind === 'settings') {
          const matchedBlock = list.find((b) => b.group_id === parsed.groupId);
          const matchedGroup = groupList.find((g) => g.id === parsed.groupId);
          if (matchedBlock) {
            setActiveBlockId(matchedBlock.id);
            setActiveViewId(null);
            setSettingsModalGroupId(matchedBlock.group_id);
            window.history.replaceState(null, '', formatBlockHash(matchedBlock.id));
            return;
          }
          if (matchedGroup) {
            if (list.length > 0) {
              setActiveBlockId(list[0].id);
              setActiveViewId(null);
            }
            setSettingsModalGroupId(matchedGroup.id);
            return;
          }
        }
        if (list.length > 0) {
          const matched =
            parsed.kind === 'block' ? list.find((b) => b.id === parsed.blockId) : undefined;
          if (matched && parsed.kind === 'block') {
            setActiveBlockId(matched.id);
            setActiveViewId(parsed.viewId);
          } else {
            setActiveBlockId(list[0].id);
            setActiveViewId(null);
          }
        }
      })
      .catch((err: unknown) => {
        if (controller.signal.aborted) return;
        setApiHealthy(false);
        setBootError(err instanceof Error ? err.message : 'Не удалось загрузить список блоков');
      });

    return () => controller.abort();
  }, [authPhase]);

  // Subscribe to global block status stream so all Sidebar indicators stay live
  useEffect(() => {
    if (authPhase !== 'authenticated') return;

    let resyncController: AbortController | null = null;
    let hadDisconnect = false;

    const refreshCatalog = () => {
      resyncController?.abort();
      const controller = new AbortController();
      resyncController = controller;
      fetchBlocks(controller.signal)
        .then((catalog) => {
          if (controller.signal.aborted) return;
          setBlocks(catalog.blocks);
          setGroups(catalog.groups);
        })
        .catch(() => {
          // ignore transient catalog refresh errors during SSE recovery
        });
    };

    const unsubscribe = subscribeAllBlockEvents({
      onStateChange: (nextState) => {
        if (nextState === 'reconnecting') {
          hadDisconnect = true;
        } else if (nextState === 'live' && hadDisconnect) {
          hadDisconnect = false;
          refreshCatalog();
        }
      },
      onEvent: (ev) => {
        if (ev.resync) {
          refreshCatalog();
          return;
        }
        if (!ev.block_id) return;
        const targetBlockId = ev.block_id;
        setBlocks((prev) =>
          prev.map((b) =>
            b.id === targetBlockId
              ? {
                  ...b,
                  sync_status: ev.sync_status ?? b.sync_status,
                  last_synced_at:
                    !ev.status_only && ev.sync_status === 'ok' && ev.ts
                      ? ev.ts
                      : b.last_synced_at,
                  last_error: ev.last_error !== undefined ? ev.last_error : b.last_error,
                  data_version: typeof ev.version === 'number' ? ev.version : b.data_version,
                }
              : b,
          ),
        );
      },
    });

    return () => {
      unsubscribe();
      resyncController?.abort();
    };
  }, [authPhase]);

  // Synchronize active block & logical view with browser Back/Forward and manual hash edits
  const hasBlocks = blocks.length > 0;
  useEffect(() => {
    if (authPhase !== 'authenticated' || !hasBlocks) return;

    const syncFromHash = () => {
      const currentBlocks = blocksRef.current;
      const currentGroups = groupsRef.current;
      if (currentBlocks.length === 0) return;

      const parsed = parseLocationHash(window.location.hash);
      if (parsed.kind === 'settings') {
        const matchedBlock = currentBlocks.find((b) => b.group_id === parsed.groupId);
        const matchedGroup = currentGroups.find((g) => g.id === parsed.groupId);
        if (matchedBlock) {
          setImportModalOpen(false);
          setActiveBlockId(matchedBlock.id);
          setActiveViewId(null);
          setSettingsModalGroupId(matchedBlock.group_id);
          return;
        }
        if (matchedGroup) {
          setImportModalOpen(false);
          setSettingsModalGroupId(matchedGroup.id);
          return;
        }
      }
      if (parsed.kind === 'block') {
        const matched = currentBlocks.find((b) => b.id === parsed.blockId);
        if (matched) {
          setSettingsModalGroupId(null);
          setImportModalOpen(false);
          setActiveBlockId(matched.id);
          setActiveViewId(parsed.viewId);
          return;
        }
      }
      if (parsed.kind === 'empty') {
        setSettingsModalGroupId(null);
        setImportModalOpen(false);
        setActiveBlockId(currentBlocks[0].id);
        setActiveViewId(null);
      }
    };

    window.addEventListener('hashchange', syncFromHash);
    window.addEventListener('popstate', syncFromHash);
    return () => {
      window.removeEventListener('hashchange', syncFromHash);
      window.removeEventListener('popstate', syncFromHash);
    };
  }, [authPhase, hasBlocks]);

  const handleAuthenticated = useCallback((username: string) => {
    setAuthUser(username);
    setAuthPhase('authenticated');
  }, []);

  const handleLogout = useCallback(() => {
    void logoutAccount()
      .catch(() => {
        // Ignore network errors on logout and still clear local UI session
      })
      .finally(() => {
        resetSessionState('login');
      });
  }, [resetSessionState]);

  const handleSelectBlock = useCallback((id: string) => {
    setSettingsModalGroupId(null);
    setImportModalOpen(false);
    setRtuToggleTarget(null);
    setAntifraudTarget(null);
    setParkingPacketTarget(null);
    setActiveBlockId(id);
    setActiveViewId(null);
    const nextHash = formatBlockHash(id);
    if (window.location.hash !== nextHash) {
      window.history.pushState(null, '', nextHash);
    }
  }, []);

  const handleChangeView = useCallback(
    (viewId: string) => {
      if (!activeBlockId) return;
      const normalized = viewId || null;
      setImportModalOpen(false);
      setActiveViewId(normalized);
      const nextHash = formatBlockHash(activeBlockId, normalized);
      if (window.location.hash !== nextHash) {
        window.history.pushState(null, '', nextHash);
      }
    },
    [activeBlockId],
  );

  const handleInvalidView = useCallback(() => {
    setActiveViewId(null);
  }, []);

  const handleOpenGroupSettings = useCallback((groupId: string) => {
    setSettingsModalGroupId(groupId);
  }, []);

  const handleCloseGroupSettings = useCallback(() => {
    setSettingsModalGroupId(null);
  }, []);

  const handleToggleSidebar = useCallback(() => {
    setSidebarCollapsed((prev) => {
      const next = !prev;
      try {
        window.localStorage.setItem(SIDEBAR_STORAGE_KEY, next ? '1' : '0');
      } catch {
        // ignore storage errors
      }
      return next;
    });
  }, []);

  const handleBlockStateHint = useCallback(
    (
      blockId: string,
      syncStatus: SyncStatus,
      lastSyncedAt: string | null,
      lastError: string | null,
    ) => {
      setBlocks((prev) =>
        prev.map((b) =>
          b.id === blockId
            ? { ...b, sync_status: syncStatus, last_synced_at: lastSyncedAt, last_error: lastError }
            : b,
        ),
      );
    },
    [],
  );

  const effectiveBlockId = authPhase === 'authenticated' ? activeBlockId : null;
  const skipTableRowFetches = effectiveBlockId === 'smg_syslog' && activeViewId !== 'events';
  const table = useBlockTable(effectiveBlockId, {
    requestedView: activeViewId,
    skipRowFetches: skipTableRowFetches,
    onBlockStateHint: handleBlockStateHint,
    onInvalidView: handleInvalidView,
  });

  // Normalize URL hash to include resolved default view (e.g. #rtu_equipment/gateways) without extra history entry
  useEffect(() => {
    if (authPhase !== 'authenticated' || !table.meta || table.meta.id !== activeBlockId) return;
    if (activeViewId !== null && table.meta.active_view !== activeViewId) return;
    const hasViews = Boolean(table.meta.views && table.meta.views.length > 0);
    const targetHash = formatBlockHash(
      table.meta.id,
      hasViews ? table.meta.active_view ?? null : null,
    );
    if (window.location.hash !== targetHash) {
      window.history.replaceState(null, '', targetHash);
    }
  }, [authPhase, activeBlockId, activeViewId, table.meta]);

  const { runAction: runTableAction, setInteractionLocked, manualRefresh } = table;
  const customMonth = table.customFilters.month;
  const customNode = table.customFilters.node;

  useEffect(() => {
    setInteractionLocked(popoverLocked || rtuToggleTarget !== null || antifraudTarget !== null);
  }, [popoverLocked, rtuToggleTarget, antifraudTarget, setInteractionLocked]);

  // Apply pending 10-min archive block -> events view filter once events view metadata loads
  useEffect(() => {
    const pending = pendingSyslogEventScopeRef.current;
    if (!pending) return;
    if (table.meta?.id !== 'smg_syslog' || table.meta?.active_view !== 'events') return;
    pendingSyslogEventScopeRef.current = null;
    table.setCustomFilter('node', pending.nodeKey);
    table.setCustomFilter('month', pending.slotLocalStart.slice(0, 7));
    table.setCustomFilter('slot', pending.slotLocalStart);
  }, [table.meta?.id, table.meta?.active_view, table.setCustomFilter]);

  const handleOpenSyslogBlockEvents = useCallback(
    (nodeKey: string, slotLocalStart: string) => {
      pendingSyslogEventScopeRef.current = { nodeKey, slotLocalStart };
      handleChangeView('events');
    },
    [handleChangeView],
  );

  const handleManualRefresh = useCallback(() => {
    if (activeBlockId === 'smg_syslog' && table.meta?.active_view === 'archives') {
      setSyslogArchiveRefreshNonce((n) => n + 1);
    }
    manualRefresh();
  }, [activeBlockId, table.meta?.active_view, manualRefresh]);

  const handleCustomFilterChange = useCallback(
    (controlId: string, value: string) => {
      if (activeBlockId === 'smg_syslog' && (controlId === 'month' || controlId === 'node') && table.customFilters.slot) {
        table.setCustomFilter('slot', '');
      }
      table.setCustomFilter(controlId, value);
    },
    [activeBlockId, table.customFilters.slot, table.setCustomFilter],
  );

  const handleCellAction = useCallback(
    (actionId: string, row: RowRecord, _col: ColumnSpec) => {
      if (actionId === 'open_smg_antifraud') {
        const rawId = row.id;
        const detailId = typeof rawId === 'number' ? rawId : Number(rawId);
        if (!Number.isInteger(detailId) || detailId <= 0) return;
        const callDate = typeof row.call_date === 'string' ? row.call_date.trim() : '';
        const callHms = typeof row.call_hms === 'string' ? row.call_hms.trim() : '';
        const callTime = callDate && callHms ? `${callDate}T${callHms}` : null;
        setAntifraudTarget({
          detailId,
          callTime,
          aNumber: typeof row.a_number === 'string' ? row.a_number : null,
          bNumber: typeof row.b_number === 'string' ? row.b_number : null,
        });
        return;
      }
      if (actionId === 'open_smg_parking_packet') {
        const rawId = row.id;
        const packetId = typeof rawId === 'number' ? rawId : Number(rawId);
        if (!Number.isInteger(packetId) || packetId <= 0) return;
        setParkingPacketTarget({
          packetId,
          packetType: typeof row.packet_type === 'string' ? row.packet_type : null,
          nodeName: typeof row.smg_node_name === 'string' ? row.smg_node_name : null,
          callingNumber: typeof row.calling_station_id === 'string' ? row.calling_station_id : null,
          calledNumber: typeof row.called_station_id === 'string' ? row.called_station_id : null,
        });
        return;
      }
      if (actionId !== 'toggle_rtu_status') return;
      const rawEqId = row.equipment_id;
      const eqId = typeof rawEqId === 'number' ? rawEqId : Number(rawEqId);
      const fullNumber = typeof row.full_number === 'string' ? row.full_number.trim() : '';
      const eqName = typeof row.equipment_name === 'string' ? row.equipment_name.trim() : '';
      const statusText = typeof row.status === 'string' ? row.status.trim() : '';
      if (!Number.isInteger(eqId) || eqId <= 0 || !fullNumber) return;
      if (statusText !== 'Активно' && statusText !== 'Неактивно') return;

      setRtuToggleTarget({
        equipmentId: eqId,
        fullNumber,
        displayNumber: formatRtuDisplayNumber(row.abc, row.local_number, fullNumber),
        equipmentName: eqName || `ID ${eqId}`,
        client: typeof row.client === 'string' && row.client.trim() ? row.client.trim() : null,
        currentEnabled: statusText === 'Активно',
      });
    },
    [],
  );

  const handleRtuToggled = useCallback(() => {
    manualRefresh();
  }, [manualRefresh]);

  const handleRunAction = useCallback(
    (action: ActionSpec) => {
      if (action.confirm && !window.confirm(action.confirm)) {
        return;
      }
      let payload: Record<string, unknown> | undefined;
      if (action.id === 'recalculate') {
        const nextPayload: Record<string, unknown> = {};
        if (customMonth) nextPayload.month = customMonth;
        if (customNode) nextPayload.node = customNode;
        if (Object.keys(nextPayload).length > 0) {
          payload = nextPayload;
        }
      }
      void runTableAction(action.id, payload);
    },
    [customMonth, customNode, runTableAction],
  );

  if (authPhase === 'checking') {
    return (
      <main className="oss-auth-page">
        <section className="oss-auth-card oss-auth-card-status">
          {authCheckError ? (
            <>
              <div className="oss-banner-error oss-auth-error" role="alert">
                {authCheckError}
              </div>
              <button
                type="button"
                className="oss-btn oss-btn-primary oss-auth-submit"
                onClick={() => setAuthCheckNonce((n) => n + 1)}
              >
                Повторить проверку
              </button>
            </>
          ) : (
            <div className="oss-auth-loading">Проверка авторизации...</div>
          )}
        </section>
      </main>
    );
  }

  if (authPhase === 'setup' || authPhase === 'login') {
    return (
      <AuthScreen
        mode={authPhase}
        setupTokenRequired={setupTokenRequired}
        onAuthenticated={handleAuthenticated}
        onModeChange={(nextMode) => setAuthPhase(nextMode)}
      />
    );
  }

  return (
    <div className="oss-shell">
      <Sidebar
        blocks={blocks}
        groups={groups}
        activeBlockId={activeBlockId}
        activeSettingsGroupId={settingsModalGroupId}
        collapsed={sidebarCollapsed}
        username={authUser}
        onSelectBlock={handleSelectBlock}
        onOpenGroupSettings={handleOpenGroupSettings}
        onToggleCollapse={handleToggleSidebar}
        onOpenChangePassword={() => setPasswordModalOpen(true)}
        onLogout={handleLogout}
      />

      <div className="oss-workspace">
        {blocks.length === 0 ? (
          <EmptyWorkspace apiHealthy={apiHealthy} error={bootError} />
        ) : table.meta && table.meta.id === activeBlockId ? (
          <>
            <Toolbar
              meta={
                table.meta.id === 'smg_syslog' && table.meta.active_view === 'archives'
                  ? {
                      ...table.meta,
                      toolbar_controls: [],
                      global_search_enabled: false,
                      export_xlsx_enabled: false,
                    }
                  : table.meta
              }
              globalSearch={table.globalSearch}
              filters={table.filters}
              customFilters={table.customFilters}
              toolbarBadges={table.toolbarBadges}
              toolbarOptions={table.toolbarOptions}
              loadedCount={table.rows.length}
              filteredTotal={table.filteredTotal}
              tableTotal={table.tableTotal}
              refreshing={table.refreshing}
              autoUpdateEnabled={table.autoUpdateEnabled}
              pendingUpdate={table.pendingUpdate}
              sseState={table.sseState}
              syncStatus={table.syncStatus}
              lastSyncedAt={table.lastSyncedAt}
              lastError={table.lastError}
              runningActionId={table.runningActionId}
              exportingXlsx={table.exportingXlsx}
              onGlobalSearchChange={table.setGlobalSearch}
              onCustomFilterChange={handleCustomFilterChange}
              onClearColumnFilter={(key) => table.setColumnFilter(key, null)}
              onClearAllFilters={table.clearAllFilters}
              onManualRefresh={handleManualRefresh}
              onToggleAutoUpdate={table.toggleAutoUpdate}
              onRunAction={handleRunAction}
              onExportXlsx={() => void table.exportXlsx()}
              onOpenImportXlsx={() => setImportModalOpen(true)}
              onChangeView={handleChangeView}
            />

            {table.error && <div className="oss-banner-error oss-inline-error">{table.error}</div>}
            {!table.error && table.syncStatus === 'error' && table.lastError && table.rows.length === 0 && (
              <div className="oss-banner-error oss-inline-error">
                Ошибка загрузки источника: {table.lastError}
              </div>
            )}

            {table.meta.id === 'smg_syslog' && table.meta.active_view === 'archives' ? (
              <SmgSyslogArchivesView
                refreshToken={syslogArchiveRefreshNonce + (table.dataVersion ?? 0)}
                onOpenBlockEvents={handleOpenSyslogBlockEvents}
              />
            ) : (
              <>
                {table.meta.id === 'smg_syslog' &&
                  table.meta.active_view === 'events' &&
                  table.customFilters.slot && (
                    <div className="oss-syslog-slot-banner">
                      <span>
                        Показаны события 10-минутного блока:{' '}
                        <strong className="is-tabular">{table.customFilters.slot.replace('T', ' ')}</strong>
                      </span>
                      <button
                        type="button"
                        className="oss-btn"
                        onClick={() => table.setCustomFilter('slot', '')}
                      >
                        Сбросить 10-мин фильтр
                      </button>
                    </div>
                  )}
                <DataTable
                  meta={table.meta}
                  rows={table.rows}
                  loading={table.loading}
                  loadingMore={table.loadingMore}
                  hasMore={table.hasMore}
                  globalSearch={table.globalSearch}
                  highlightSearch={table.meta.global_search_enabled !== false ? table.appliedGlobalSearch : ''}
                  filters={table.filters}
                  customFilters={table.customFilters}
                  sort={table.sort}
                  onApplyFilter={table.setColumnFilter}
                  onChangeSort={table.setSort}
                  onLoadMore={table.loadMore}
                  onPopoverLockChange={setPopoverLocked}
                  onCellAction={handleCellAction}
                />
              </>
            )}
          </>
        ) : (
          <div className="oss-table-status">
            {table.error ? table.error : 'Загрузка блока данных...'}
          </div>
        )}
      </div>

      <BlockSettingsModal groupId={settingsModalGroupId} onClose={handleCloseGroupSettings} />
      <ImportXlsxModal
        open={importModalOpen}
        meta={table.meta}
        onClose={() => setImportModalOpen(false)}
        onImported={() => table.manualRefresh()}
      />
      <ChangePasswordModal
        open={passwordModalOpen}
        username={authUser ?? ''}
        onClose={() => setPasswordModalOpen(false)}
      />
      <RtuStatusToggleModal
        target={rtuToggleTarget}
        onClose={() => setRtuToggleTarget(null)}
        onToggled={handleRtuToggled}
      />
      <SmgAntifraudModal
        target={antifraudTarget}
        onClose={() => setAntifraudTarget(null)}
      />
      <SmgParkingPacketModal
        target={parkingPacketTarget}
        onClose={() => setParkingPacketTarget(null)}
      />
    </div>
  );
};
