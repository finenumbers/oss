import React, { useCallback, useEffect, useState } from 'react';
import {
  downloadSmgSyslogArchiveBlock,
  downloadSmgSyslogArchiveRange,
  fetchSmgSyslogArchivesTree,
} from '../api/client';
import type { SmgSyslogArchiveBlockItem, SmgSyslogArchiveTreeResponse } from '../api/types';
import { formatIsoDateTimeToRu } from '../utils/dateFormat';
import { DownloadIcon } from './Icons';

interface SmgSyslogArchivesViewProps {
  refreshToken: number;
  onOpenBlockEvents?: (nodeKey: string, slotLocalStart: string) => void;
}

const RU_MONTHS: Record<number, string> = {
  1: 'Январь',
  2: 'Февраль',
  3: 'Март',
  4: 'Апрель',
  5: 'Май',
  6: 'Июнь',
  7: 'Июль',
  8: 'Август',
  9: 'Сентябрь',
  10: 'Октябрь',
  11: 'Ноябрь',
  12: 'Декабрь',
};

const countFmt = new Intl.NumberFormat('ru-RU');

export function formatBytesCompact(bytes: number | null | undefined): string {
  if (bytes === null || bytes === undefined || !Number.isFinite(bytes)) return '—';
  if (bytes < 1024) return `${bytes} Б`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} КБ`;
  if (bytes < 1024 * 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(2)} МБ`;
  return `${(bytes / (1024 * 1024 * 1024)).toFixed(2)} ГБ`;
}

function pad2(n: number): string {
  return String(n).padStart(2, '0');
}

export const SmgSyslogArchivesView: React.FC<SmgSyslogArchivesViewProps> = ({
  refreshToken,
  onOpenBlockEvents,
}) => {
  const [tree, setTree] = useState<SmgSyslogArchiveTreeResponse | null>(null);
  const [selection, setSelection] = useState<{
    node_key: string | null;
    year: number | null;
    month: number | null;
    day: number | null;
    hour: number | null;
  }>({
    node_key: null,
    year: null,
    month: null,
    day: null,
    hour: null,
  });
  const [loading, setLoading] = useState<boolean>(true);
  const [error, setError] = useState<string | null>(null);
  const [downloadingKey, setDownloadingKey] = useState<string | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setError(null);
    fetchSmgSyslogArchivesTree(selection, controller.signal)
      .then((data) => {
        if (controller.signal.aborted) return;
        setTree(data);
        setLoading(false);
      })
      .catch((err: unknown) => {
        if (controller.signal.aborted) return;
        setError(err instanceof Error ? err.message : 'Не удалось загрузить каталог архивов Syslog');
        setLoading(false);
      });
    return () => controller.abort();
  }, [selection, refreshToken]);

  const handleSelectNode = useCallback((nodeKey: string) => {
    setSelection({ node_key: nodeKey, year: null, month: null, day: null, hour: null });
  }, []);

  const handleSelectYear = useCallback(
    (year: number) => {
      setSelection((prev) => ({
        node_key: prev.node_key ?? tree?.selected.node_key ?? null,
        year,
        month: null,
        day: null,
        hour: null,
      }));
    },
    [tree],
  );

  const handleSelectMonth = useCallback(
    (month: number) => {
      setSelection((prev) => ({
        node_key: prev.node_key ?? tree?.selected.node_key ?? null,
        year: prev.year ?? tree?.selected.year ?? null,
        month,
        day: null,
        hour: null,
      }));
    },
    [tree],
  );

  const handleSelectDay = useCallback(
    (day: number) => {
      setSelection((prev) => ({
        node_key: prev.node_key ?? tree?.selected.node_key ?? null,
        year: prev.year ?? tree?.selected.year ?? null,
        month: prev.month ?? tree?.selected.month ?? null,
        day,
        hour: null,
      }));
    },
    [tree],
  );

  const handleSelectHour = useCallback(
    (hour: number) => {
      setSelection((prev) => ({
        node_key: prev.node_key ?? tree?.selected.node_key ?? null,
        year: prev.year ?? tree?.selected.year ?? null,
        month: prev.month ?? tree?.selected.month ?? null,
        day: prev.day ?? tree?.selected.day ?? null,
        hour,
      }));
    },
    [tree],
  );

  const handleDownloadBlock = useCallback(
    async (block: SmgSyslogArchiveBlockItem, format: 'auto' | 'log') => {
      const key = `block:${block.id}:${format}`;
      setDownloadingKey(key);
      setError(null);
      try {
        await downloadSmgSyslogArchiveBlock(block.id, format);
      } catch (err: unknown) {
        setError(err instanceof Error ? err.message : 'Ошибка скачивания блока Syslog');
      } finally {
        setDownloadingKey(null);
      }
    },
    [],
  );

  const handleDownloadRange = useCallback(
    async (scope: 'day' | 'hour') => {
      if (!tree?.selected.node_key || !tree.selected.year || !tree.selected.month || !tree.selected.day) {
        return;
      }
      const key = `range:${scope}`;
      setDownloadingKey(key);
      setError(null);
      try {
        await downloadSmgSyslogArchiveRange({
          node_key: tree.selected.node_key,
          year: tree.selected.year,
          month: tree.selected.month,
          day: tree.selected.day,
          hour: scope === 'hour' ? tree.selected.hour : null,
          format: 'gz',
        });
      } catch (err: unknown) {
        setError(err instanceof Error ? err.message : 'Ошибка скачивания архива Syslog');
      } finally {
        setDownloadingKey(null);
      }
    },
    [tree],
  );

  const selected = tree?.selected;
  const activeNode = tree?.nodes.find((n) => n.node_key === selected?.node_key) ?? null;

  return (
    <div className="oss-syslog-explorer">
      {error && <div className="oss-banner-error oss-inline-error">{error}</div>}

      <div className="oss-syslog-nav">
        <div className="oss-syslog-nav-row">
          <span className="oss-syslog-nav-label">Узел SMG</span>
          <div className="oss-syslog-pills" role="tablist" aria-label="Узлы SMG">
            {tree && tree.nodes.length === 0 && (
              <span className="oss-syslog-empty-hint">
                Нет настроенных шлюзов SMG-1016M — добавьте их в настройках блока «Трафик SMG»
              </span>
            )}
            {tree?.nodes.map((n) => {
              const isSelected = n.node_key === selected?.node_key;
              return (
                <button
                  key={n.node_key}
                  type="button"
                  role="tab"
                  aria-selected={isSelected}
                  className={`oss-syslog-pill${isSelected ? ' is-selected' : ''}${n.has_active ? ' has-active' : ''}`}
                  onClick={() => handleSelectNode(n.node_key)}
                  title={`${n.node_name} (${n.address || n.node_key}, ${n.timezone}) — ${countFmt.format(n.block_count)} блоков, ${formatBytesCompact(n.total_disk_bytes)}`}
                >
                  {n.has_active && <span className="oss-syslog-live-dot" aria-hidden="true" />}
                  <span>{n.node_name}</span>
                  <span className="oss-syslog-pill-meta">{n.timezone}</span>
                  <span className="oss-syslog-pill-count">{countFmt.format(n.block_count)}</span>
                </button>
              );
            })}
          </div>
          {activeNode && (
            <div className="oss-syslog-node-stats is-tabular">
              <span>{activeNode.address}</span>
              <span>•</span>
              <span>{countFmt.format(activeNode.total_lines)} строк</span>
              <span>•</span>
              <span>{formatBytesCompact(activeNode.total_disk_bytes)}</span>
            </div>
          )}
        </div>

        {tree && tree.years.length > 0 && (
          <div className="oss-syslog-nav-row">
            <span className="oss-syslog-nav-label">Год</span>
            <div className="oss-syslog-pills">
              {tree.years.map((y) => (
                <button
                  key={y.value}
                  type="button"
                  className={`oss-syslog-pill is-tabular${y.value === selected?.year ? ' is-selected' : ''}`}
                  onClick={() => handleSelectYear(y.value)}
                >
                  {y.has_active && <span className="oss-syslog-live-dot" aria-hidden="true" />}
                  <span>{y.value}</span>
                  <span className="oss-syslog-pill-count">{formatBytesCompact(y.disk_bytes)}</span>
                </button>
              ))}
            </div>
          </div>
        )}

        {tree && tree.months.length > 0 && (
          <div className="oss-syslog-nav-row">
            <span className="oss-syslog-nav-label">Месяц</span>
            <div className="oss-syslog-pills">
              {tree.months.map((m) => (
                <button
                  key={m.value}
                  type="button"
                  className={`oss-syslog-pill${m.value === selected?.month ? ' is-selected' : ''}`}
                  onClick={() => handleSelectMonth(m.value)}
                >
                  {m.has_active && <span className="oss-syslog-live-dot" aria-hidden="true" />}
                  <span>{RU_MONTHS[m.value] ?? pad2(m.value)}</span>
                  <span className="oss-syslog-pill-count">{formatBytesCompact(m.disk_bytes)}</span>
                </button>
              ))}
            </div>
          </div>
        )}

        {tree && tree.days.length > 0 && (
          <div className="oss-syslog-nav-row">
            <span className="oss-syslog-nav-label">День</span>
            <div className="oss-syslog-pills">
              {tree.days.map((d) => (
                <button
                  key={d.value}
                  type="button"
                  className={`oss-syslog-pill is-tabular${d.value === selected?.day ? ' is-selected' : ''}`}
                  onClick={() => handleSelectDay(d.value)}
                  title={`${pad2(d.value)}.${pad2(selected?.month ?? 1)}.${selected?.year ?? ''} — ${d.block_count} блоков (${formatBytesCompact(d.disk_bytes)})`}
                >
                  {d.has_active && <span className="oss-syslog-live-dot" aria-hidden="true" />}
                  <span>{pad2(d.value)}</span>
                </button>
              ))}
            </div>
            {selected?.day != null && (
              <button
                type="button"
                className="oss-btn oss-syslog-range-btn"
                disabled={downloadingKey !== null}
                onClick={() => void handleDownloadRange('day')}
                title="Скачать объединённый .log.gz архив за весь выбранный день"
              >
                <DownloadIcon size={11} />
                <span>{downloadingKey === 'range:day' ? 'Загрузка...' : 'День (.gz)'}</span>
              </button>
            )}
          </div>
        )}

        {tree && tree.hours.length > 0 && (
          <div className="oss-syslog-nav-row">
            <span className="oss-syslog-nav-label">Час</span>
            <div className="oss-syslog-pills">
              {tree.hours.map((h) => (
                <button
                  key={h.value}
                  type="button"
                  className={`oss-syslog-pill is-tabular${h.value === selected?.hour ? ' is-selected' : ''}`}
                  onClick={() => handleSelectHour(h.value)}
                  title={`${pad2(h.value)}:00–${pad2(h.value)}:59 — ${h.block_count} блоков (${formatBytesCompact(h.disk_bytes)})`}
                >
                  {h.has_active && <span className="oss-syslog-live-dot" aria-hidden="true" />}
                  <span>{pad2(h.value)}:00</span>
                </button>
              ))}
            </div>
            {selected?.hour != null && (
              <button
                type="button"
                className="oss-btn oss-syslog-range-btn"
                disabled={downloadingKey !== null}
                onClick={() => void handleDownloadRange('hour')}
                title="Скачать объединённый .log.gz архив за выбранный час"
              >
                <DownloadIcon size={11} />
                <span>{downloadingKey === 'range:hour' ? 'Загрузка...' : 'Час (.gz)'}</span>
              </button>
            )}
          </div>
        )}
      </div>

      <div className="oss-table-viewport">
        {loading && !tree ? (
          <div className="oss-table-status">Загрузка каталога 10-минутных архивов Syslog...</div>
        ) : !tree || tree.blocks.length === 0 ? (
          <div className="oss-table-status">
            {activeNode
              ? `Для узла «${activeNode.node_name}» ещё нет принятых Syslog-данных. Включите приём Syslog (UDP 5514) в настройках «Трафик SMG» и направьте шлюз на порт 5514.`
              : 'Архивы Syslog отсутствуют.'}
          </div>
        ) : (
          <table className="oss-table">
            <thead>
              <tr>
                <th className="oss-th" style={{ width: 135 }}>10-мин блок</th>
                <th className="oss-th" style={{ width: 145 }}>Статус</th>
                <th className="oss-th" style={{ width: 100 }}>Строк</th>
                <th className="oss-th" style={{ width: 115 }}>Исходный</th>
                <th className="oss-th" style={{ width: 115 }}>Архив</th>
                <th className="oss-th" style={{ width: 160 }}>Последняя запись</th>
                <th className="oss-th" style={{ width: 220 }}>Файл</th>
                <th className="oss-th" style={{ width: 195 }}>Действия</th>
              </tr>
            </thead>
            <tbody>
              {tree.blocks.map((b) => (
                <tr
                  key={b.id}
                  className={`oss-tr${b.is_active ? ' is-tone-info' : ''}`}
                >
                  <td className="oss-td is-tabular is-bold-black">
                    {b.interval_label}
                  </td>
                  <td className="oss-td">
                    {b.is_active ? 'Активный (.log)' : 'Архив (.log.gz)'}
                  </td>
                  <td className="oss-td align-right is-tabular">
                    {countFmt.format(b.line_count)}
                  </td>
                  <td className="oss-td align-right is-tabular">
                    {formatBytesCompact(b.raw_bytes)}
                  </td>
                  <td className="oss-td align-right is-tabular">
                    {b.is_compressed ? formatBytesCompact(b.compressed_bytes) : '—'}
                  </td>
                  <td className="oss-td is-tabular">
                    {b.last_received_at ? formatIsoDateTimeToRu(b.last_received_at) : '—'}
                  </td>
                  <td className="oss-td is-tabular" title={b.rel_path}>
                    {b.rel_path}
                  </td>
                  <td className="oss-td">
                    <span className="oss-syslog-row-actions">
                      <button
                        type="button"
                        className="oss-cell-action-btn is-active"
                        disabled={downloadingKey !== null}
                        onClick={() => void handleDownloadBlock(b, 'auto')}
                        title={b.is_compressed ? 'Скачать .log.gz' : 'Скачать текущий .log'}
                      >
                        {downloadingKey === `block:${b.id}:auto`
                          ? '...'
                          : b.is_compressed
                            ? 'Скачать .gz'
                            : 'Скачать .log'}
                      </button>
                      {b.is_compressed && (
                        <button
                          type="button"
                          className="oss-cell-action-btn"
                          disabled={downloadingKey !== null}
                          onClick={() => void handleDownloadBlock(b, 'log')}
                          title="Скачать распакованный .log"
                        >
                          {downloadingKey === `block:${b.id}:log` ? '...' : '.log'}
                        </button>
                      )}
                      {onOpenBlockEvents && (
                        <button
                          type="button"
                          className="oss-cell-action-btn"
                          onClick={() => onOpenBlockEvents(b.node_key, b.slot_local_start)}
                          title="Открыть индексированные события этого 10-минутного блока"
                        >
                          События
                        </button>
                      )}
                    </span>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>
    </div>
  );
};
