import React from 'react';
import type { SseConnectionState } from '../api/sse';
import type {
  ActionSpec,
  BlockMeta,
  ColumnFilter,
  ColumnType,
  CustomFilterMap,
  FilterMap,
  SyncStatus,
  ToolbarOption,
} from '../api/types';
import { isFilterActive } from '../state/useBlockTable';
import { formatFacetValue } from './ColumnPopover';
import { DownloadIcon, RefreshIcon, SearchIcon, UploadIcon } from './Icons';
import { IpLookupInput } from './IpLookupInput';
import { formatPhoneMaskChip, hasActivePhoneMask, PhoneMaskInput } from './PhoneMaskInput';

interface ToolbarProps {
  meta: BlockMeta;
  globalSearch: string;
  filters: FilterMap;
  customFilters: CustomFilterMap;
  toolbarBadges: Record<string, number>;
  toolbarOptions: Record<string, ToolbarOption[]>;
  loadedCount: number;
  filteredTotal: number;
  tableTotal: number;
  refreshing: boolean;
  autoUpdateEnabled: boolean;
  pendingUpdate: boolean;
  sseState: SseConnectionState;
  syncStatus: SyncStatus;
  lastSyncedAt: string | null;
  lastError: string | null;
  runningActionId: string | null;
  exportingXlsx: boolean;
  onGlobalSearchChange: (val: string) => void;
  onCustomFilterChange: (controlId: string, val: string) => void;
  onClearColumnFilter: (colKey: string) => void;
  onClearAllFilters: () => void;
  onManualRefresh: () => void;
  onToggleAutoUpdate: () => void;
  onRunAction: (action: ActionSpec) => void;
  onExportXlsx: () => void;
  onOpenImportXlsx: () => void;
  onChangeView: (viewId: string) => void;
}

const numberFmt = new Intl.NumberFormat('ru-RU');

export function summarizeFilter(
  filter: ColumnFilter,
  columnType?: ColumnType,
  columnFormat?: string | null,
): string {
  const parts: string[] = [];
  if (filter.contains?.trim()) {
    parts.push(`«${filter.contains.trim()}»`);
  }
  const valCount = (filter.values?.length ?? 0) + (filter.include_null ? 1 : 0);
  if (valCount > 0) {
    if (valCount === 1) {
      parts.push(
        filter.include_null
          ? '(Пусто)'
          : formatFacetValue(filter.values?.[0] ?? '', columnType, columnFormat),
      );
    } else {
      parts.push(`${valCount} знач.`);
    }
  }
  if (filter.min_value || filter.max_value) {
    const minStr = filter.min_value
      ? formatFacetValue(filter.min_value, columnType, columnFormat)
      : '…';
    const maxStr = filter.max_value
      ? formatFacetValue(filter.max_value, columnType, columnFormat)
      : '…';
    parts.push(`${minStr}..${maxStr}`);
  }
  return parts.join(', ');
}

function formatSyncTime(iso: string | null): string {
  if (!iso) return '';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return '';
  return d.toLocaleTimeString('ru-RU', { hour: '2-digit', minute: '2-digit', second: '2-digit' });
}

export const Toolbar: React.FC<ToolbarProps> = ({
  meta,
  globalSearch,
  filters,
  customFilters,
  toolbarBadges,
  toolbarOptions,
  loadedCount,
  filteredTotal,
  tableTotal,
  refreshing,
  autoUpdateEnabled,
  pendingUpdate,
  sseState,
  syncStatus,
  lastSyncedAt,
  lastError,
  runningActionId,
  exportingXlsx,
  onGlobalSearchChange,
  onCustomFilterChange,
  onClearColumnFilter,
  onClearAllFilters,
  onManualRefresh,
  onToggleAutoUpdate,
  onRunAction,
  onExportXlsx,
  onOpenImportXlsx,
  onChangeView,
}) => {
  const showGlobalSearch = meta.global_search_enabled !== false;
  const activeFilterEntries = Object.entries(filters).filter(([, flt]) => isFilterActive(flt));
  const activeCustomEntries = meta.toolbar_controls.filter((ctrl) => {
    if (ctrl.is_scope) return false;
    const val = customFilters[ctrl.id];
    if (ctrl.kind === 'phone_mask_10') return hasActivePhoneMask(val);
    return Boolean(val?.trim());
  });
  const hasAnyFilter =
    (showGlobalSearch && Boolean(globalSearch.trim())) ||
    activeFilterEntries.length > 0 ||
    activeCustomEntries.length > 0;

  const colByKey = new Map(meta.columns.map((c) => [c.key, c]));
  const syncTimeStr = formatSyncTime(lastSyncedAt);

  return (
    <header className="oss-toolbar">
      <div className="oss-toolbar-row">
        <div className="oss-toolbar-left">
          <h1 className="oss-block-title">{meta.title}</h1>

          {meta.views && meta.views.length > 0 && (
            <select
              className="oss-view-select"
              value={meta.active_view ?? ''}
              onChange={(e) => onChangeView(e.target.value)}
              aria-label="Логическая часть таблицы"
              title="Переключение части таблицы"
            >
              {meta.views.map((v) => (
                <option key={v.id} value={v.id}>
                  {v.label}
                </option>
              ))}
            </select>
          )}

          {meta.toolbar_controls.map((ctrl) =>
            ctrl.kind === 'month_select' || ctrl.kind === 'select' ? (
              (() => {
                const options = toolbarOptions[ctrl.id] ?? meta.toolbar_options?.[ctrl.id] ?? [];
                const defaultOpt = options.find((o) => o.default) ?? options[0];
                const rawSelected = customFilters[ctrl.id];
                const hasSelectedInOpts =
                  rawSelected != null && options.some((o) => o.value === rawSelected);
                const selectedVal = hasSelectedInOpts ? rawSelected : (defaultOpt?.value ?? '');
                const selectTitle =
                  ctrl.placeholder ??
                  (ctrl.kind === 'month_select' ? 'Выбор месяца (UTC)' : ctrl.label);
                return (
                  <select
                    key={`${meta.id}:${meta.active_view ?? ''}:${ctrl.id}`}
                    className={`oss-view-select${ctrl.kind === 'month_select' ? ' oss-month-select' : ' oss-scope-select'}`}
                    value={selectedVal}
                    disabled={options.length === 0}
                    onChange={(e) => onCustomFilterChange(ctrl.id, e.target.value)}
                    aria-label={ctrl.label}
                    title={selectTitle}
                  >
                    {options.length === 0 ? (
                      <option value="">{ctrl.placeholder ?? `${ctrl.label}: нет данных`}</option>
                    ) : (
                      options.map((opt) => (
                        <option key={opt.value} value={opt.value}>
                          {opt.label}
                        </option>
                      ))
                    )}
                  </select>
                );
              })()
            ) : ctrl.kind === 'phone_mask_10' ? (
              <PhoneMaskInput
                key={`${meta.id}:${meta.active_view ?? ''}:${ctrl.id}`}
                label={ctrl.label}
                value={customFilters[ctrl.id] ?? ''}
                onChange={(val) => onCustomFilterChange(ctrl.id, val)}
              />
            ) : ctrl.kind === 'ip_lookup' ? (
              <IpLookupInput
                key={`${meta.id}:${meta.active_view ?? ''}:${ctrl.id}`}
                label={ctrl.label}
                placeholder={ctrl.placeholder}
                value={customFilters[ctrl.id] ?? ''}
                onChange={(val) => onCustomFilterChange(ctrl.id, val)}
              />
            ) : ctrl.kind === 'checkbox_toggle' ? (
              (() => {
                const checked = customFilters[ctrl.id] === '1';
                const badgeCount = toolbarBadges[ctrl.id];
                const hasBadge = typeof badgeCount === 'number';
                const tone = ctrl.tone ?? 'default';
                const hasAlertCount = hasBadge && badgeCount > 0;
                return (
                  <label
                    key={`${meta.id}:${meta.active_view ?? ''}:${ctrl.id}`}
                    className={`oss-toolbar-toggle tone-${tone}${checked ? ' is-active' : ''}${hasAlertCount ? ' has-alert' : ''}`}
                    title={ctrl.label}
                  >
                    <input
                      type="checkbox"
                      className="oss-toolbar-toggle-input"
                      checked={checked}
                      onChange={(e) => onCustomFilterChange(ctrl.id, e.target.checked ? '1' : '')}
                    />
                    <span className="oss-toolbar-toggle-label">{ctrl.label}</span>
                    {hasBadge && (
                      <span
                        className={`oss-toggle-badge tone-${tone}${badgeCount === 0 ? ' is-zero' : ''}`}
                      >
                        {numberFmt.format(badgeCount)}
                      </span>
                    )}
                  </label>
                );
              })()
            ) : null,
          )}

          {showGlobalSearch && (
            <div className="oss-search-box">
              <SearchIcon className="oss-search-icon" />
              <input
                type="text"
                className="oss-search-input"
                value={globalSearch}
                onChange={(e) => onGlobalSearchChange(e.target.value)}
                placeholder={meta.global_search_placeholder ?? 'Поиск...'}
                aria-label="Глобальный поиск по таблице"
              />
              {globalSearch && (
                <button
                  type="button"
                  className="oss-search-clear"
                  onClick={() => onGlobalSearchChange('')}
                  title="Очистить поиск"
                  aria-label="Очистить глобальный поиск"
                >
                  ×
                </button>
              )}
            </div>
          )}

          <div className="oss-counter" title="Загружено / Отфильтровано / Всего в таблице">
            <span>{numberFmt.format(loadedCount)}</span>
            <span className="oss-counter-sep">/</span>
            <strong>{numberFmt.format(filteredTotal)}</strong>
            {filteredTotal !== tableTotal && (
              <span className="oss-counter-total">из {numberFmt.format(tableTotal)}</span>
            )}
          </div>
        </div>

        <div className="oss-toolbar-right">
          {(meta.export_xlsx_enabled || meta.import_xlsx_enabled || meta.actions.length > 0) && (
            <div className="oss-actions-slot">
              {meta.import_xlsx_enabled && (
                <button
                  type="button"
                  className="oss-btn"
                  title="Загрузить и обновить данные из файла XLSX"
                  onClick={onOpenImportXlsx}
                >
                  <UploadIcon size={12} />
                  <span>Импорт XLSX</span>
                </button>
              )}
              {meta.export_xlsx_enabled && (
                <button
                  type="button"
                  className="oss-btn"
                  disabled={exportingXlsx}
                  title={`Сохранить текущую выборку (${numberFmt.format(filteredTotal)} строк) в файл XLSX`}
                  onClick={onExportXlsx}
                >
                  <DownloadIcon size={12} />
                  <span>{exportingXlsx ? 'Экспорт...' : 'Экспорт XLSX'}</span>
                </button>
              )}
              {meta.actions.map((action) => (
                <button
                  key={action.id}
                  type="button"
                  className="oss-btn"
                  disabled={runningActionId !== null || syncStatus === 'running'}
                  title={action.description ?? action.label}
                  onClick={() => onRunAction(action)}
                >
                  {runningActionId === action.id || (action.id === 'sync_now' && syncStatus === 'running')
                    ? 'Обновление...'
                    : action.label}
                </button>
              ))}
            </div>
          )}

          <button
            type="button"
            className={`oss-btn oss-live-btn ${autoUpdateEnabled ? 'is-live' : 'is-paused'}`}
            onClick={onToggleAutoUpdate}
            title={
              syncStatus === 'error' && lastError
                ? `Ошибка синхронизации: ${lastError}`
                : autoUpdateEnabled
                  ? `Автообновление активно (SSE: ${sseState}${syncTimeStr ? `, обн. ${syncTimeStr}` : ''}). Нажмите для паузы`
                  : 'Автообновление на паузе. Нажмите для возобновления'
            }
          >
            <span
              className={`oss-live-dot ${
                pendingUpdate
                  ? 'is-pending'
                  : !autoUpdateEnabled
                    ? 'is-paused'
                    : syncStatus === 'error'
                      ? 'is-error'
                      : syncStatus === 'running'
                        ? 'is-connecting'
                        : sseState === 'live'
                          ? 'is-live'
                          : 'is-connecting'
              }`}
            />
            <span>{autoUpdateEnabled ? (pendingUpdate ? 'Ждет' : 'Авто') : 'Пауза'}</span>
            {syncTimeStr && <span className="oss-sync-time">{syncTimeStr}</span>}
          </button>

          <button
            type="button"
            className={`oss-btn oss-btn-icon ${refreshing ? 'is-spinning' : ''}`}
            onClick={onManualRefresh}
            title="Обновить таблицу сейчас"
            aria-label="Обновить таблицу"
          >
            <RefreshIcon />
          </button>
        </div>
      </div>

      {hasAnyFilter && (
        <div className="oss-filter-bar">
          {activeCustomEntries.map((ctrl) => {
            const formattedCustomVal =
              ctrl.kind === 'phone_mask_10'
                ? formatPhoneMaskChip(customFilters[ctrl.id] ?? '')
                : (customFilters[ctrl.id] ?? '');
            const chipTitle =
              ctrl.kind === 'checkbox_toggle'
                ? ctrl.label
                : `${ctrl.label}: ${formattedCustomVal}`;
            return (
              <span key={ctrl.id} className="oss-chip">
                <span className="oss-chip-text" title={chipTitle}>
                  {ctrl.kind === 'checkbox_toggle' ? (
                    <span className="oss-chip-key">{ctrl.label}</span>
                  ) : (
                    <>
                      <span className="oss-chip-key">{ctrl.label}:</span> {formattedCustomVal}
                    </>
                  )}
                </span>
                <button
                  type="button"
                  onClick={() => onCustomFilterChange(ctrl.id, '')}
                  aria-label={`Сбросить ${ctrl.label}`}
                >
                  ×
                </button>
              </span>
            );
          })}
          {showGlobalSearch && globalSearch.trim() && (
            <span className="oss-chip">
              <span className="oss-chip-text" title={`Поиск: ${globalSearch.trim()}`}>
                <span className="oss-chip-key">Поиск:</span> {globalSearch.trim()}
              </span>
              <button type="button" onClick={() => onGlobalSearchChange('')} aria-label="Сбросить поиск">
                ×
              </button>
            </span>
          )}
          {activeFilterEntries.map(([colKey, flt]) => {
            const colSpec = colByKey.get(colKey);
            const colLabel = colSpec?.label ?? colKey;
            const summary = summarizeFilter(flt, colSpec?.type, colSpec?.format);
            return (
              <span key={colKey} className="oss-chip">
                <span className="oss-chip-text" title={`${colLabel}: ${summary}`}>
                  <span className="oss-chip-key">{colLabel}:</span> {summary}
                </span>
                <button
                  type="button"
                  onClick={() => onClearColumnFilter(colKey)}
                  aria-label={`Сбросить фильтр ${colLabel}`}
                >
                  ×
                </button>
              </span>
            );
          })}
          <button type="button" className="oss-link-btn" onClick={onClearAllFilters}>
            Сбросить все
          </button>
        </div>
      )}
    </header>
  );
};
