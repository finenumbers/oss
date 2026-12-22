import React, { useMemo } from 'react';
import type { BlockGroupSummary, BlockSummary } from '../api/types';
import finenumbersLogo from '../assets/finenumbers-logo.png';
import { CollapseIcon, GearIcon, KeyIcon, LogoutIcon, UserIcon, renderBlockIcon } from './Icons';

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
            return (
              <div key={group.id} className="oss-nav-group">
                {group.name && !collapsed && (
                  <div className={`oss-nav-group-row ${isSettingsActive ? 'is-settings-active' : ''}`}>
                    <div className="oss-nav-group-label">
                      <span className="oss-nav-group-title">{group.name}</span>
                    </div>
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
