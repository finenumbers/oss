import React, { useCallback, useEffect, useState } from 'react';
import { fetchSmgParkingPacket } from '../api/client';
import type { SmgParkingPacketDetailResponse } from '../api/types';
import { formatIsoDateTimeToRu } from '../utils/dateFormat';

export interface SmgParkingPacketTarget {
  packetId: number;
  packetType: string | null;
  nodeName: string | null;
  callingNumber: string | null;
  calledNumber: string | null;
}

interface SmgParkingPacketModalProps {
  target: SmgParkingPacketTarget | null;
  onClose: () => void;
}

type ModalTab = 'attributes' | 'raw';

export const SmgParkingPacketModal: React.FC<SmgParkingPacketModalProps> = ({
  target,
  onClose,
}) => {
  const [data, setData] = useState<SmgParkingPacketDetailResponse | null>(null);
  const [loading, setLoading] = useState<boolean>(false);
  const [error, setError] = useState<string | null>(null);
  const [tab, setTab] = useState<ModalTab>('attributes');
  const [copied, setCopied] = useState<boolean>(false);

  useEffect(() => {
    if (!target) {
      setData(null);
      setError(null);
      setTab('attributes');
      setCopied(false);
      return;
    }
    const controller = new AbortController();
    setLoading(true);
    setError(null);
    setTab('attributes');
    setCopied(false);

    fetchSmgParkingPacket(target.packetId, controller.signal)
      .then((res) => {
        if (controller.signal.aborted) return;
        setData(res);
        setLoading(false);
      })
      .catch((err: unknown) => {
        if (controller.signal.aborted) return;
        setError(err instanceof Error ? err.message : 'Не удалось загрузить данные пакета паркинга');
        setLoading(false);
      });
    return () => controller.abort();
  }, [target]);

  useEffect(() => {
    if (!target) return;
    const onKeyDown = (ev: KeyboardEvent) => {
      if (ev.key === 'Escape') {
        ev.preventDefault();
        onClose();
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [target, onClose]);

  const handleCopyRaw = useCallback(async () => {
    if (!data?.raw_packet) return;
    try {
      await navigator.clipboard.writeText(data.raw_packet);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
    } catch {
      // ignore clipboard errors in restricted contexts
    }
  }, [data?.raw_packet]);

  if (!target) return null;

  const nodeLabel = data?.smg_node_name || target.nodeName || 'Неизвестный';
  const packetTypeLabel = data?.packet_type || target.packetType || 'RADIUS';
  const callingLabel = data?.calling_station_id || target.callingNumber || '—';
  const calledLabel = data?.called_station_id || target.calledNumber || '—';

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
        aria-labelledby="oss-parking-packet-modal-title"
      >
        <header className="oss-modal-header">
          <div>
            <h2 id="oss-parking-packet-modal-title" className="oss-modal-title">
              Пакет Паркинга ({packetTypeLabel})
            </h2>
            <p className="oss-modal-subtitle is-tabular">
              {nodeLabel}
              {data?.smg_timezone ? ` (${data.smg_timezone})` : ''}
              {data?.packet_time_utc ? ` • ${formatIsoDateTimeToRu(data.packet_time_utc)} UTC` : ''}
              {` • ${callingLabel} → ${calledLabel}`}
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
          {loading && <div className="oss-table-status">Загрузка данных пакета паркинга...</div>}
          {error && <div className="oss-banner-error">{error}</div>}

          {!loading && data && (
            <>
              <div className="oss-af-summary-grid">
                <div className="oss-af-kv">
                  <span className="oss-af-k">Узел связи / IP шлюза</span>
                  <span className="oss-af-v is-tabular">
                    <strong>{data.smg_node_name ?? 'Неизвестный'}</strong>
                    {data.src_ip
                      ? ` (${data.src_ip}${data.src_port != null ? `:${data.src_port}` : ''})`
                      : ''}
                  </span>
                </div>
                <div className="oss-af-kv">
                  <span className="oss-af-k">Время (UTC / Локальное SMG)</span>
                  <span className="oss-af-v is-tabular">
                    <strong>
                      {data.packet_time_utc ? `${formatIsoDateTimeToRu(data.packet_time_utc)} UTC` : '—'}
                    </strong>
                    {data.packet_time_local && data.smg_timezone
                      ? ` • ${formatIsoDateTimeToRu(data.packet_time_local)} (${data.smg_timezone})`
                      : ''}
                  </span>
                </div>
                <div className="oss-af-kv">
                  <span className="oss-af-k">А-номер (вх → исх)</span>
                  <span className="oss-af-v is-tabular">
                    <strong>{data.calling_station_id ?? '—'}</strong>
                    {data.src_number_out && data.src_number_out !== data.calling_station_id
                      ? ` → ${data.src_number_out}`
                      : ''}
                  </span>
                </div>
                <div className="oss-af-kv">
                  <span className="oss-af-k">Б-номер (вх → исх)</span>
                  <span className="oss-af-v is-tabular">
                    <strong>{data.called_station_id ?? '—'}</strong>
                    {data.dst_number_out && data.dst_number_out !== data.called_station_id
                      ? ` → ${data.dst_number_out}`
                      : ''}
                  </span>
                </div>
                <div className="oss-af-kv">
                  <span className="oss-af-k">Транки (Вх → Исх)</span>
                  <span className="oss-af-v">
                    {data.in_trunk ?? '—'} → {data.out_trunk ?? '—'}
                  </span>
                </div>
                <div className="oss-af-kv">
                  <span className="oss-af-k">Conf-ID / Session-ID</span>
                  <span className="oss-af-v is-tabular">
                    {data.h323_conf_id ?? '—'}
                    {data.acct_session_id ? ` / ${data.acct_session_id}` : ''}
                  </span>
                </div>
              </div>

              <div className="oss-af-tabs-bar">
                <div className="oss-af-tabs" role="tablist">
                  <button
                    type="button"
                    role="tab"
                    aria-selected={tab === 'attributes'}
                    className={`oss-af-tab${tab === 'attributes' ? ' is-active' : ''}`}
                    onClick={() => setTab('attributes')}
                  >
                    Атрибуты ({data.attributes.length})
                  </button>
                  <button
                    type="button"
                    role="tab"
                    aria-selected={tab === 'raw'}
                    className={`oss-af-tab${tab === 'raw' ? ' is-active' : ''}`}
                    onClick={() => setTab('raw')}
                  >
                    Исходный пакет
                  </button>
                </div>
                <span className="oss-af-match-note is-tabular">
                  {data.source_file} • пакет #{data.packet_no} • смещение {data.byte_offset}
                </span>
              </div>

              {tab === 'attributes' && (
                <div className="oss-af-attr-box">
                  <table className="oss-table oss-af-attr-table">
                    <thead>
                      <tr>
                        <th className="oss-th" style={{ width: '38%' }}>
                          Атрибут RADIUS
                        </th>
                        <th className="oss-th">Значение</th>
                      </tr>
                    </thead>
                    <tbody>
                      {data.attributes.map((attr, idx) => (
                        <tr key={`${attr.key}-${idx}`} className="oss-tr">
                          <td className="oss-td is-tabular">
                            {attr.avpair_key ? `${attr.key} → ${attr.avpair_key}` : attr.key}
                          </td>
                          <td className="oss-td is-tabular is-bold-black">
                            {attr.avpair_value ?? attr.value}
                          </td>
                        </tr>
                      ))}
                      {data.attributes.length === 0 && (
                        <tr className="oss-tr">
                          <td className="oss-td" colSpan={2}>
                            Нет разобранных атрибутов
                          </td>
                        </tr>
                      )}
                    </tbody>
                  </table>
                </div>
              )}

              {tab === 'raw' && (
                <div className="oss-af-raw-panel">
                  <div className="oss-af-raw-block">
                    <div className="oss-af-raw-head">
                      <span className="is-tabular">
                        {data.source_file} (offset {data.byte_offset})
                      </span>
                      <button
                        type="button"
                        className="oss-btn"
                        onClick={() => void handleCopyRaw()}
                      >
                        {copied ? 'Скопировано' : 'Копировать'}
                      </button>
                    </div>
                    <pre className="oss-af-pre">{data.raw_packet || '—'}</pre>
                  </div>
                </div>
              )}
            </>
          )}
        </div>
      </section>
    </div>
  );
};
