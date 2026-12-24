import React, { useCallback, useEffect, useMemo, useState } from 'react';
import type { BlockGroupSummary, BlockSummary, SyncStatus } from '../api/types';
import finenumbersLogo from '../assets/finenumbers-logo.png';
import {
  ChevronDownIcon,
  CollapseIcon,
  GearIcon,
  KeyIcon,
  LogoutIcon,
  UserIcon,
  renderBlockIcon,
} from './Icons';

export const SIDEBAR_COLLAPSED_GROUPS_KEY = 'oss_sidebar_collapsed_groups';

export const DEFAULT_COLLAPSED_GROUPS: readonly string[] = [
  'itoolabs',
  'directories',
  'variables',
];

export function parseCollapsedGroups(raw: string | null): Set<string> {
  if (raw === null) return new Set(DEFAULT_COLLAPSED_GROUPS);
  try {
    const parsed: unknown = JSON.parse(raw);
    if (!Array.isArray(parsed)) return new Set(DEFAULT_COLLAPSED_GROUPS);
    return new Set(parsed.filter((item): item is string => typeof item === 'string' && item.length > 0));
  } catch {
    return new Set(DEFAULT_COLLAPSED_GROUPS);
  }
}

export function serializeCollapsedGroups(groups: ReadonlySet<string>): string {
  return JSON.stringify(Array.from(groups).sort());
}

export function toggleCollapsedGroup(prev: ReadonlySet<string>, groupId: string): Set<string> {
  const next = new Set(prev);
  if (next.has(groupId)) {
    next.delete(groupId);
  } else {
    next.add(groupId);
  }
  return next;
}

function getGroupAlertStatus(items: readonly BlockSummary[]): SyncStatus | null {
  if (items.some((b) => b.sync_status === 'error')) return 'error';
  if (items.some((b) => b.sync_status === 'running')) return 'running';
  return null;
}

interface SidebarProps {
  blocks: BlockSummary[];
  groups: BlockGroupSummary[];
  activeBlockId: string | null;
  activeSettingsGroupId: string | null;
  collapsed: boolean;
  username: string | null;
  onSelectBlock: (blockId: string) => void;
  onOpenGroupSettings: (groupId: string) => void;
  onToggleCollapse: () => void;
  onOpenChangePassword: () => void;
  onLogout: () => void;
}

interface SidebarGroup {
  id: string;
  name: string | null;
  items: BlockSummary[];
}

function formatBlockStatusTitle(block: BlockSummary): string {
  if (block.sync_status === 'error' && block.last_error) {
    return `Ошибка: ${block.last_error}`;
  }
  if (block.last_synced_at) {
    const d = new Date(block.last_synced_at);
    if (!Number.isNaN(d.getTime())) {
      const timeStr = d.toLocaleTimeString('ru-RU', {
        hour: '2-digit',
        minute: '2-digit',
        second: '2-digit',
      });
      return `Статус синхронизации: ${block.sync_status} (обн. ${timeStr})`;
    }
  }
  return `Статус синхронизации: ${block.sync_status}`;
}

export const Sidebar: React.FC<SidebarProps> = ({
  blocks,
  groups,
  activeBlockId,
  activeSettingsGroupId,
  collapsed,
  username,
  onSelectBlock,
  onOpenGroupSettings,
  onToggleCollapse,
  onOpenChangePassword,
  onLogout,
}) => {
  const [collapsedGroups, setCollapsedGroups] = useState<Set<string>>(() => {
    try {
      return parseCollapsedGroups(window.localStorage.getItem(SIDEBAR_COLLAPSED_GROUPS_KEY));
    } catch {
      return new Set();
    }
  });

  useEffect(() => {
    try {
      window.localStorage.setItem(
        SIDEBAR_COLLAPSED_GROUPS_KEY,
        serializeCollapsedGroups(collapsedGroups),
      );
    } catch {
      // ignore storage quota or privacy-mode errors
    }
  }, [collapsedGroups]);

  const handleToggleGroup = useCallback((groupId: string) => {
    setCollapsedGroups((prev) => toggleCollapsedGroup(prev, groupId));
  }, []);

  const grouped = useMemo(() => {
    const result: SidebarGroup[] = [];
    const byId = new Map<string, SidebarGroup>();

    for (const grp of groups) {
      const entry: SidebarGroup = { id: grp.id, name: grp.title, items: [] };
      byId.set(grp.id, entry);
      result.push(entry);
    }

    for (const block of blocks) {
      const groupId = block.group_id || block.id;
      let entry = byId.get(groupId);
      if (!entry) {
        entry = { id: groupId, name: block.group, items: [] };
        byId.set(groupId, entry);
        result.push(entry);
      }
      entry.items.push(block);
    }
    return result;
  }, [blocks, groups]);

  return (
    <aside className={`oss-sidebar ${collapsed ? 'is-collapsed' : ''}`} aria-label="Навигация блоков данных">
      <div className="oss-sidebar-header">
        {!collapsed && (
          <div className="oss-brand" title="Finenumbers OSS Platform">
            <img
              src={finenumbersLogo}
              alt="Finenumbers"
              width={1914}
              height={512}
              className="oss-brand-logo"
              draggable={false}
            />
          </div>
        )}
        <button
          type="button"
          className="oss-icon-btn"
          onClick={onToggleCollapse}
          title={collapsed ? 'Развернуть панель' : 'Свернуть панель'}
          aria-label={collapsed ? 'Развернуть навигацию' : 'Свернуть навигацию'}
        >
          <CollapseIcon collapsed={collapsed} />
        </button>
      </div>

      <nav className="oss-sidebar-nav">
        {grouped.length === 0 ? (
          !collapsed && <div className="oss-sidebar-empty">Блоки данных еще не подключены</div>
        ) : (
          grouped.map((group) => {
            const isSettingsActive = activeSettingsGroupId === group.id;
            const isGroupCollapsed = Boolean(group.name) && !collapsed && collapsedGroups.has(group.id);
            const hasActiveChild = group.items.some((b) => b.id === activeBlockId);
            const alertStatus = isGroupCollapsed ? getGroupAlertStatus(group.items) : null;
            const itemsId = `oss-nav-group-items-${group.id}`;

            return (
              <div
                key={group.id}
                className={`oss-nav-group ${isGroupCollapsed ? 'is-group-collapsed' : ''}`}
              >
                {group.name && !collapsed && (
                  <div className={`oss-nav-group-row ${isSettingsActive ? 'is-settings-active' : ''}`}>
                    <button
                      type="button"
                      className={`oss-nav-group-toggle ${isGroupCollapsed ? 'is-collapsed' : ''} ${
                        isGroupCollapsed && hasActiveChild ? 'has-active-child' : ''
                      }`}
                      onClick={() => handleToggleGroup(group.id)}
                      aria-expanded={!isGroupCollapsed}
                      aria-controls={itemsId}
                      title={
                        isGroupCollapsed
                          ? `Развернуть блок «${group.name}»`
                          : `Свернуть блок «${group.name}»`
                      }
                    >
                      <ChevronDownIcon size={11} className="oss-nav-group-chevron" />
                      <span className="oss-nav-group-title">{group.name}</span>
                      {alertStatus && (
                        <span
                          className={`oss-status-dot status-${alertStatus} oss-nav-group-alert-dot`}
                          aria-hidden="true"
                        />
                      )}
                    </button>
                    <button
                      type="button"
                      className={`oss-nav-gear-btn ${isSettingsActive ? 'is-active' : ''}`}
                      onClick={() => onOpenGroupSettings(group.id)}
                      title={`Настройки блока «${group.name}»`}
                      aria-label={`Настройки блока «${group.name}»`}
                      aria-haspopup="dialog"
                    >
                      <GearIcon size={14} />
                    </button>
                  </div>
                )}

                <div
                  id={itemsId}
                  className={`oss-nav-group-items ${isGroupCollapsed ? 'is-collapsed' : ''}`}
                  aria-hidden={isGroupCollapsed ? true : undefined}
                  inert={isGroupCollapsed}
                >
                  <div className="oss-nav-group-items-inner">
                    {group.items.length === 0 && !collapsed && (
                      <div className="oss-nav-group-empty">Разделы еще не добавлены</div>
                    )}

                    {group.items.map((block) => {
                      const isActive = block.id === activeBlockId;
                      return (
                        <button
                          key={block.id}
                          type="button"
                          className={`oss-nav-item ${isActive ? 'is-active' : ''}`}
                          onClick={() => onSelectBlock(block.id)}
                          title={block.description ? `${block.title} — ${block.description}` : block.title}
                          aria-current={isActive ? 'page' : undefined}
                        >
                          <span className="oss-nav-icon">{renderBlockIcon(block.icon)}</span>
                          {!collapsed && (
                            <span className="oss-nav-label" data-label={block.title}>
                              {block.title}
                            </span>
                          )}
                          <span
                            className={`oss-status-dot status-${block.sync_status}`}
                            title={formatBlockStatusTitle(block)}
                          />
                        </button>
                      );
                    })}
                  </div>
                </div>
              </div>
            );
          })
        )}
      </nav>

      {username && (
        <div className="oss-sidebar-footer">
          {!collapsed && (
            <div className="oss-sidebar-user" title={`Пользователь: ${username}`}>
              <UserIcon size={13} className="oss-sidebar-user-icon" />
              <span className="oss-sidebar-username">{username}</span>
            </div>
          )}
          <div className="oss-sidebar-user-actions">
            <button
              type="button"
              className="oss-icon-btn"
              onClick={onOpenChangePassword}
              title={collapsed ? `Сменить пароль (${username})` : 'Сменить пароль'}
              aria-label="Сменить пароль"
              aria-haspopup="dialog"
            >
              <KeyIcon size={14} />
            </button>
            <button
              type="button"
              className="oss-icon-btn oss-logout-btn"
              onClick={onLogout}
              title="Выйти"
              aria-label="Выйти из системы"
            >
              <LogoutIcon size={14} />
            </button>
          </div>
        </div>
      )}
    </aside>
  );
};
