import React, { useCallback, useEffect, useState } from 'react';
import {
  downloadSmgSyslogArchiveBlock,
  fetchSmgCdrAntifraud,
  fetchSmgCdrArchiveContext,
} from '../api/client';
import type {
  SmgAntifraudArchiveContextResponse,
  SmgAntifraudResponse,
  SmgAntifraudServerLine,
  SmgAntifraudTransaction,
} from '../api/types';
import { formatIsoDateTimeToRu } from '../utils/dateFormat';
import { DownloadIcon } from './Icons';

export interface SmgAntifraudTarget {
  detailId: number;
  callTime: string | null;
  aNumber: string | null;
  bNumber: string | null;
}

interface SmgAntifraudModalProps {
  target: SmgAntifraudTarget | null;
  onClose: () => void;
}

type ModalTab = 'structured' | 'raw' | 'archive';

function statusBadgeClass(status: string): string {
  const low = status.toLowerCase();
  if (low === 'accept' || low === 'response') return 'is-ok';
  if (low === 'reject') return 'is-reject';
  if (low === 'timeout' || low === 'error') return 'is-warn';
  return 'is-neutral';
}

function formatStatusLabel(status: string): string {
  const low = status.toLowerCase();
  if (low === 'accept') return 'Access-Accept';
  if (low === 'reject') return 'Access-Reject';
  if (low === 'response') return 'Accounting-Response';
  if (low === 'timeout') return 'Timeout';
  if (low === 'error') return 'Ошибка';
  return status;
}

function categoryToneClass(category: string): string {
  if (category === 'Пропущен' || category === 'Accept') return 'oss-af-tone-pass';
  if (category === 'Заблокирован' || category === 'Reject') return 'oss-af-tone-block';
  if (
    category === 'Отказ не применён' ||
    category === 'Нет ответа' ||
    category === 'Снят без ответа' ||
    category === 'Ошибка'
  ) {
    return 'oss-af-tone-warn';
  }
  return '';
}

function formatServerDisplay(server: string | null, name?: string | null): string {
  if (name && server) return `${name} (${server})`;
  return name || server || '—';
}

function renderServerLineTail(row: SmgAntifraudServerLine): string {
  const parts: string[] = [];
  if (row.outcome === 'accept' || row.outcome === 'reject') {
    if (row.reply_time_ms != null) parts.push(`${row.reply_time_ms} мс`);
    if (row.outcome === 'reject' && row.released) parts.push('вызов снят');
  }
  parts.push(`запрос ${row.request_id}`);
  if (row.show_attempt) parts.push(`попытка ${row.attempt}`);
  return `, ${parts.join(', ')}`;
}

export const SmgAntifraudModal: React.FC<SmgAntifraudModalProps> = ({ target, onClose }) => {
  const [data, setData] = useState<SmgAntifraudResponse | null>(null);
  const [loading, setLoading] = useState<boolean>(false);
  const [error, setError] = useState<string | null>(null);
  const [tab, setTab] = useState<ModalTab>('structured');
  const [archiveCtx, setArchiveCtx] = useState<SmgAntifraudArchiveContextResponse | null>(null);
  const [archiveLoading, setArchiveLoading] = useState<boolean>(false);
  const [archiveError, setArchiveError] = useState<string | null>(null);
  const [copiedId, setCopiedId] = useState<string | null>(null);
  const [downloadingBlockId, setDownloadingBlockId] = useState<number | null>(null);

  useEffect(() => {
    if (!target) {
      setData(null);
      setArchiveCtx(null);
      setError(null);
      setArchiveError(null);
      setTab('structured');
      return;
    }
    const controller = new AbortController();
    setLoading(true);
    setError(null);
    setArchiveCtx(null);
    setArchiveError(null);
    setTab('structured');

    fetchSmgCdrAntifraud(target.detailId, target.callTime, controller.signal)
      .then((res) => {
        if (controller.signal.aborted) return;
        setData(res);
        setLoading(false);
      })
      .catch((err: unknown) => {
        if (controller.signal.aborted) return;
        setError(err instanceof Error ? err.message : 'Не удалось загрузить АнтиФрод-данные из Syslog');
        setLoading(false);
      });
    return () => controller.abort();
  }, [target]);

  useEffect(() => {
    if (!target) return;
    const onKeyDown = (ev: KeyboardEvent) => {
      if (ev.key === 'Escape') {
        onClose();
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [target, onClose]);

  const handleLoadArchiveContext = useCallback(async () => {
    if (!target || !data) return;
    setArchiveLoading(true);
    setArchiveError(null);
    try {
      const firstCtx = data.transactions.find((t) => t.call_ctx)?.call_ctx ?? null;
      const res = await fetchSmgCdrArchiveContext(target.detailId, {
        callTime: data.call.call_time,
        callCtx: firstCtx,
      });
      setArchiveCtx(res);
    } catch (err: unknown) {
      setArchiveError(err instanceof Error ? err.message : 'Ошибка чтения 10-минутного архива Syslog');
    } finally {
      setArchiveLoading(false);
    }
  }, [target, data]);

  const handleCopyText = useCallback(async (key: string, text: string) => {
    try {
      await navigator.clipboard.writeText(text);
      setCopiedId(key);
      window.setTimeout(() => setCopiedId((cur) => (cur === key ? null : cur)), 1800);
    } catch {
      // ignore clipboard errors
    }
  }, []);

  const handleDownloadArchive = useCallback(async (blockId: number) => {
    setDownloadingBlockId(blockId);
    try {
      await downloadSmgSyslogArchiveBlock(blockId, 'auto');
    } catch (err: unknown) {
      setArchiveError(err instanceof Error ? err.message : 'Ошибка скачивания архива');
    } finally {
      setDownloadingBlockId(null);
    }
  }, []);

  if (!target) return null;

  const call = data?.call;

  return (
    <div
      className="oss-modal-backdrop"
      role="presentation"
      onMouseDown={(ev) => {
        if (ev.target === ev.currentTarget) onClose();
      }}
    >
      <section
        className="oss-modal oss-antifraud-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="oss-antifraud-modal-title"
      >
        <header className="oss-modal-header">
          <div>
            <h2 id="oss-antifraud-modal-title" className="oss-modal-title">
              АнтиФрод (Syslog RADIUS)
            </h2>
            <p className="oss-modal-subtitle is-tabular">
              {call
                ? `${call.node_name} (${call.source_timezone}) • ${call.call_date ?? ''} ${call.call_hms ?? ''} • ${call.a_number ?? '—'} → ${call.b_number ?? '—'}`
                : `${target.aNumber ?? '—'} → ${target.bNumber ?? '—'}`}
            </p>
          </div>
          <button
            type="button"
            className="oss-modal-close"
            onClick={onClose}
            aria-label="Закрыть"
          >
            ✕
          </button>
        </header>

        <div className="oss-modal-body oss-antifraud-body">
          {loading && <div className="oss-table-status">Загрузка АнтиФрод-данных из Syslog...</div>}
          {error && <div className="oss-banner-error">{error}</div>}

          {!loading && data && call && (
            <>
              <div className="oss-af-summary-grid">
                <div className="oss-af-kv">
                  <span className="oss-af-k">А-номер / Сторона А</span>
                  <span className="oss-af-v is-tabular">
                    <strong>{call.a_number ?? '—'}</strong>
                    {call.a_party ? ` (${call.a_party})` : ''}
                  </span>
                </div>
                <div className="oss-af-kv">
                  <span className="oss-af-k">Б-номер / Сторона Б</span>
                  <span className="oss-af-v is-tabular">
                    <strong>{call.b_number ?? '—'}</strong>
                    {call.b_party ? ` (${call.b_party})` : ''}
                  </span>
                </div>
                <div className="oss-af-kv">
                  <span className="oss-af-k">RADIUS Session-ID (CDR)</span>
                  <span className="oss-af-v is-tabular">{call.radius_acct_session_id ?? '—'}</span>
                </div>
                <div className="oss-af-kv">
                  <span className="oss-af-k">Транки (Вх → Исх)</span>
                  <span className="oss-af-v">
                    {call.in_trunk ?? '—'} → {call.out_trunk ?? '—'}
                  </span>
                </div>
                <div className="oss-af-kv">
                  <span className="oss-af-k">Завершение / Сторона</span>
                  <span className="oss-af-v">
                    {call.release_code ?? '—'}
                    {call.release_side ? ` (${call.release_side})` : ''}
                  </span>
                </div>
                <div className="oss-af-kv">
                  <span className="oss-af-k">Отклонивший RADIUS-сервер</span>
                  <span className="oss-af-v is-tabular">
                    {call.rejecting_radius_server ? (
                      <span className="oss-af-badge is-reject">
                        {formatServerDisplay(
                          call.rejecting_radius_server,
                          call.rejecting_radius_server_name,
                        )}
                      </span>
                    ) : (
                      '—'
                    )}
                  </span>
                </div>
              </div>

              {data.summary && (data.summary.servers.length > 0 || data.summary.category !== 'Нет') && (
                <div className="oss-af-exchange-box">
                  <div className="oss-af-exchange-head">
                    <div className="oss-af-exchange-kv">
                      <span>
                        Результат:{' '}
                        <strong className={categoryToneClass(data.summary.category)}>
                          {data.summary.category}
                        </strong>
                      </span>
                      {data.summary.exchange_status && (
                        <span>
                          Статус: <strong>{data.summary.exchange_status}</strong>
                        </span>
                      )}
                    </div>
                    {(data.summary.delays.dev ||
                      data.summary.delays.prod ||
                      data.summary.delays.parking) && (
                      <div className="oss-af-delay-pills is-tabular">
                        {data.summary.delays.dev && (
                          <span className="oss-af-delay-pill">
                            Dev AF: <strong>{data.summary.delays.dev} мс</strong>
                          </span>
                        )}
                        {data.summary.delays.prod && (
                          <span className="oss-af-delay-pill">
                            Prod AF: <strong>{data.summary.delays.prod} мс</strong>
                          </span>
                        )}
                        {data.summary.delays.parking && (
                          <span className="oss-af-delay-pill">
                            Parking: <strong>{data.summary.delays.parking} мс</strong>
                          </span>
                        )}
                      </div>
                    )}
                  </div>
                  {data.summary.servers.length > 0 && (
                    <div className="oss-af-exchange-lines is-tabular">
                      {data.summary.servers.map((srv, sIdx) => (
                        <div
                          key={`${srv.server_ip ?? 'none'}-${srv.request_id}-${srv.attempt}-${sIdx}`}
                          className="oss-af-srv-line"
                        >
                          <span className="oss-af-srv-name">{srv.server_label}</span>
                          <span>{' — '}</span>
                          {srv.outcome === 'accept' ? (
                            <span className="oss-af-tone-pass">{srv.outcome_label}</span>
                          ) : srv.outcome === 'reject' ? (
                            <span className="oss-af-tone-block">{srv.outcome_label}</span>
                          ) : (
                            <span className="oss-af-srv-muted">{srv.outcome_label}</span>
                          )}
                          <span>{renderServerLineTail(srv)}</span>
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              )}

              <div className="oss-af-tabs-bar">
                <div className="oss-af-tabs" role="tablist">
                  <button
                    type="button"
                    role="tab"
                    aria-selected={tab === 'structured'}
                    className={`oss-af-tab${tab === 'structured' ? ' is-active' : ''}`}
                    onClick={() => setTab('structured')}
                  >
                    Транзакции RADIUS ({data.transactions.length})
                  </button>
                  <button
                    type="button"
                    role="tab"
                    aria-selected={tab === 'raw'}
                    className={`oss-af-tab${tab === 'raw' ? ' is-active' : ''}`}
                    onClick={() => setTab('raw')}
                  >
                    Сырой лог RADIUS
                  </button>
                  <button
                    type="button"
                    role="tab"
                    aria-selected={tab === 'archive'}
                    className={`oss-af-tab${tab === 'archive' ? ' is-active' : ''}`}
                    onClick={() => setTab('archive')}
                  >
                    10-мин архив ({data.archive_blocks.length})
                  </button>
                </div>
                <span className="oss-af-match-note">
                  {data.match_method === 'session_id'
                    ? 'Точная привязка по Session-ID / h323-conf-id'
                    : data.match_method === 'time_numbers'
                      ? 'Привязка по узлу, времени и номерам'
                      : 'Нет записей Syslog RADIUS для этого звонка'}
                </span>
              </div>

              {tab === 'structured' && (
                <div className="oss-af-tx-list">
                  {data.transactions.length === 0 ? (
                    <div className="oss-af-empty">
                      В Syslog не найдено RADIUS-транзакций Антифрода по этому звонку.
                      {data.archive_blocks.length > 0 &&
                        ' Вы можете просканировать или скачать 10-минутный архив на вкладке «10-мин архив».'}
                    </div>
                  ) : (
                    data.transactions.map((tx: SmgAntifraudTransaction, idx: number) => (
                      <div key={tx.id} className="oss-af-tx-card">
                        <div className="oss-af-tx-head">
                          <span className="oss-af-tx-title">
                            #{idx + 1} • {tx.packet_kind === 'accounting' ? 'Accounting-Request' : 'Access-Request'}
                            {tx.request_type ? ` (${tx.request_type})` : ''}
                            {tx.request_id ? ` [ID ${tx.request_id}]` : ''}
                            {(tx.send_count ?? 1) > 1 ? ` • попыток: ${tx.send_count}` : ''}
                          </span>
                          <span className={`oss-af-badge ${statusBadgeClass(tx.reply_status)}`}>
                            {tx.retries_exhausted && tx.reply_status === 'timeout'
                              ? 'Повторы исчерпаны'
                              : formatStatusLabel(tx.reply_status)}
                            {tx.reply_time_ms != null ? ` • ${tx.reply_time_ms} мс` : ''}
                          </span>
                        </div>

                        <div className="oss-af-tx-meta is-tabular">
                          <span>Время SMG: {tx.event_time ? formatIsoDateTimeToRu(tx.event_time) : '—'}</span>
                          <span>Контекст: {tx.call_ctx ? `[${tx.call_ctx}]` : '—'}</span>
                          <span>Порт: {tx.port_name ?? '—'}</span>
                          <span>
                            RADIUS-сервер: {formatServerDisplay(tx.radius_server, tx.radius_server_name)}
                          </span>
                          {tx.reply_message && (
                            <span className="oss-af-highlight-err">Reply-Message: {tx.reply_message}</span>
                          )}
                          {tx.release_cause && (
                            <span className="oss-af-highlight-err">Отбой: {tx.release_cause}</span>
                          )}
                        </div>

                        <div className="oss-af-attrs-columns">
                          <div className="oss-af-attr-box">
                            <div className="oss-af-attr-box-title">
                              Атрибуты запроса ({tx.request_attrs.length})
                              {tx.request_attrs_inherited && (
                                <span style={{ fontWeight: 400, opacity: 0.75 }}>
                                  {tx.request_attrs_source_request_id
                                    ? ` — из запроса ${tx.request_attrs_source_request_id}`
                                    : ' — из первого запроса'}
                                </span>
                              )}
                            </div>
                            <table className="oss-table oss-af-attr-table">
                              <thead>
                                <tr>
                                  <th className="oss-th" style={{ width: '42%' }}>Атрибут</th>
                                  <th className="oss-th">Значение</th>
                                </tr>
                              </thead>
                              <tbody>
                                {tx.request_attrs.map((attr, aIdx) => (
                                  <tr key={`${attr.key}-${aIdx}`} className="oss-tr">
                                    <td className="oss-td is-tabular">
                                      {attr.avpair_key ? `${attr.key} → ${attr.avpair_key}` : attr.key}
                                    </td>
                                    <td className="oss-td is-tabular is-bold-black">
                                      {attr.avpair_value ?? attr.value}
                                    </td>
                                  </tr>
                                ))}
                                {tx.request_attrs.length === 0 && (
                                  <tr className="oss-tr">
                                    <td className="oss-td" colSpan={2}>Нет атрибутов</td>
                                  </tr>
                                )}
                              </tbody>
                            </table>
                          </div>

                          <div className="oss-af-attr-box">
                            <div className="oss-af-attr-box-title">
                              Атрибуты ответа ({tx.reply_attrs.length})
                            </div>
                            <table className="oss-table oss-af-attr-table">
                              <thead>
                                <tr>
                                  <th className="oss-th" style={{ width: '42%' }}>Атрибут</th>
                                  <th className="oss-th">Значение</th>
                                </tr>
                              </thead>
                              <tbody>
                                {tx.reply_attrs.map((attr, aIdx) => (
                                  <tr key={`${attr.key}-${aIdx}`} className="oss-tr">
                                    <td className="oss-td is-tabular">
                                      {attr.avpair_key ? `${attr.key} → ${attr.avpair_key}` : attr.key}
                                    </td>
                                    <td className="oss-td is-tabular is-bold-black">
                                      {attr.avpair_value ?? attr.value}
                                    </td>
                                  </tr>
                                ))}
                                {tx.reply_attrs.length === 0 && (
                                  <tr className="oss-tr">
                                    <td className="oss-td" colSpan={2}>Нет дополнительных атрибутов ответа</td>
                                  </tr>
                                )}
                              </tbody>
                            </table>
                          </div>
                        </div>
                      </div>
                    ))
                  )}
                </div>
              )}

              {tab === 'raw' && (
                <div className="oss-af-raw-panel">
                  {data.transactions.length === 0 ? (
                    <div className="oss-af-empty">Нет сохранённых строк RADIUS Syslog для этого звонка.</div>
                  ) : (
                    data.transactions.map((tx, idx) => (
                      <div key={tx.id} className="oss-af-raw-block">
                        <div className="oss-af-raw-head">
                          <span>
                            Транзакция #{idx + 1} {tx.call_ctx ? `[${tx.call_ctx}]` : ''}
                          </span>
                          <button
                            type="button"
                            className="oss-btn"
                            onClick={() => void handleCopyText(`tx-${tx.id}`, tx.raw_lines)}
                          >
                            {copiedId === `tx-${tx.id}` ? 'Скопировано' : 'Копировать'}
                          </button>
                        </div>
                        <pre className="oss-af-pre">{tx.raw_lines || '—'}</pre>
                      </div>
                    ))
                  )}
                </div>
              )}

              {tab === 'archive' && (
                <div className="oss-af-archive-panel">
                  {archiveError && <div className="oss-banner-error">{archiveError}</div>}
                  <div className="oss-af-archive-actions">
                    <div className="oss-af-archive-files">
                      {data.archive_blocks.length === 0 ? (
                        <span className="oss-syslog-empty-hint">
                          10-минутные архивы Syslog для этого периода отсутствуют.
                        </span>
                      ) : (
                        data.archive_blocks.map((ab) => (
                          <button
                            key={ab.id}
                            type="button"
                            className="oss-btn"
                            disabled={downloadingBlockId !== null}
                            onClick={() => void handleDownloadArchive(ab.id)}
                          >
                            <DownloadIcon size={11} />
                            <span>
                              {downloadingBlockId === ab.id
                                ? 'Загрузка...'
                                : `Скачать ${ab.interval_label} (${ab.is_active ? '.log' : '.log.gz'})`}
                            </span>
                          </button>
                        ))
                      )}
                    </div>
                    {data.archive_blocks.length > 0 && (
                      <button
                        type="button"
                        className="oss-btn oss-btn-primary"
                        disabled={archiveLoading}
                        onClick={() => void handleLoadArchiveContext()}
                      >
                        {archiveLoading
                          ? 'Поиск в 10-мин архиве...'
                          : 'Извлечь все строки вызова из архива'}
                      </button>
                    )}
                  </div>

                  {archiveCtx && (
                    <div className="oss-af-raw-block">
                      <div className="oss-af-raw-head">
                        <span>
                          Найдено строк: {archiveCtx.line_count} (проверено файлов: {archiveCtx.scanned_files})
                        </span>
                        {archiveCtx.lines.length > 0 && (
                          <button
                            type="button"
                            className="oss-btn"
                            onClick={() => void handleCopyText('archive-ctx', archiveCtx.lines.join('\n'))}
                          >
                            {copiedId === 'archive-ctx' ? 'Скопировано' : 'Копировать'}
                          </button>
                        )}
                      </div>
                      <pre className="oss-af-pre">
                        {archiveCtx.lines.length > 0
                          ? archiveCtx.lines.join('\n')
                          : 'Совпадающих строк в 10-минутном архиве не найдено.'}
                      </pre>
                    </div>
                  )}
                </div>
              )}
            </>
          )}
        </div>
      </section>
    </div>
  );
};
