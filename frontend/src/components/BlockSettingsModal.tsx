import React, { useEffect, useId, useMemo, useRef, useState } from 'react';
import { fetchGroupSettings, saveGroupSettings, testGroupConnection } from '../api/client';
import type {
  CollectorScheduleSummary,
  ConnectionTestResponse,
  ConnectionTestSpec,
  GroupSettingsResponse,
  SettingFieldItem,
  SettingListRow,
} from '../api/types';

type DraftSettingValue = string | boolean | SettingListRow[];

function toDraftValue(f: SettingFieldItem): DraftSettingValue {
  if (f.type === 'boolean') return Boolean(f.value);
  if (f.type === 'items_list') {
    if (!Array.isArray(f.value)) return [];
    return f.value.map((row) => ({ ...row }));
  }
  return String(f.value ?? '');
}
import { EyeIcon, GearIcon } from './Icons';

interface BlockSettingsModalProps {
  groupId: string | null;
  onClose: () => void;
}

interface SettingsSectionGroup {
  title: string;
  url: string | null;
  description: string | null;
  fields: SettingFieldItem[];
  schedule: CollectorScheduleSummary | null;
  connectionTests: ConnectionTestSpec[];
}

function formatDateTime(iso: string | null, timeZone?: string): string {
  if (!iso) return '';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return '';
  try {
    return d.toLocaleString('ru-RU', {
      day: '2-digit',
      month: '2-digit',
      year: 'numeric',
      hour: '2-digit',
      minute: '2-digit',
      ...(timeZone ? { timeZone } : {}),
    });
  } catch {
    return d.toLocaleString('ru-RU', {
      day: '2-digit',
      month: '2-digit',
      year: 'numeric',
      hour: '2-digit',
      minute: '2-digit',
    });
  }
}

function isFieldVisible(
  field: SettingFieldItem,
  draftValues: Record<string, DraftSettingValue>,
  fieldMap: Map<string, SettingFieldItem>,
  visited = new Set<string>(),
): boolean {
  if (!field.visible_when) return true;
  const { key: depKey, value: expected } = field.visible_when;
  if (visited.has(depKey)) return true;
  visited.add(depKey);

  const depField = fieldMap.get(depKey);
  if (depField && !isFieldVisible(depField, draftValues, fieldMap, visited)) {
    return false;
  }

  const current = draftValues[depKey];
  const currentStr =
    typeof current === 'boolean'
      ? current
        ? 'true'
        : 'false'
      : typeof current === 'string'
        ? current
        : '';
  return currentStr === expected;
}

export const BlockSettingsModal: React.FC<BlockSettingsModalProps> = ({ groupId, onClose }) => {
  const dialogRef = useRef<HTMLDialogElement | null>(null);
  const sessionIdRef = useRef(0);
  const saveAbortRef = useRef<AbortController | null>(null);
  const testAbortsRef = useRef<Map<string, AbortController>>(new Map());
  const titleId = useId();
  const formId = useId();

  const [data, setData] = useState<GroupSettingsResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [savedMessage, setSavedMessage] = useState<string | null>(null);

  const [draftValues, setDraftValues] = useState<Record<string, DraftSettingValue>>({});
  const [clearKeys, setClearKeys] = useState<Record<string, boolean>>({});
  const [revealedSecrets, setRevealedSecrets] = useState<Record<string, boolean>>({});
  const [testingById, setTestingById] = useState<Record<string, boolean>>({});
  const [testResultsById, setTestResultsById] = useState<Record<string, ConnectionTestResponse>>({});

  // Sync native <dialog> modal state with React groupId prop
  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;

    if (groupId) {
      if (!dialog.open) {
        dialog.showModal();
      }
    } else if (dialog.open) {
      dialog.close();
    }
  }, [groupId]);

  // Light-dismiss fallback for browsers without native <dialog closedby="any"> (e.g. Safari)
  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog || 'closedBy' in HTMLDialogElement.prototype) return;

    const isOutside = (e: PointerEvent): boolean => {
      const r = dialog.getBoundingClientRect();
      return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
    };

    let pressedOutside = false;
    const onPointerDown = (e: PointerEvent) => {
      pressedOutside = isOutside(e);
    };
    const onPointerUp = (e: PointerEvent) => {
      if (pressedOutside && isOutside(e) && dialog.open) {
        dialog.close();
      }
      pressedOutside = false;
    };

    dialog.addEventListener('pointerdown', onPointerDown);
    dialog.addEventListener('pointerup', onPointerUp);
    return () => {
      dialog.removeEventListener('pointerdown', onPointerDown);
      dialog.removeEventListener('pointerup', onPointerUp);
    };
  }, []);

  // Load settings when opened for a groupId
  useEffect(() => {
    const sessionId = ++sessionIdRef.current;
    saveAbortRef.current?.abort();
    saveAbortRef.current = null;
    for (const ctrl of testAbortsRef.current.values()) {
      ctrl.abort();
    }
    testAbortsRef.current.clear();
    setSaving(false);

    if (!groupId) {
      setData(null);
      setError(null);
      setSavedMessage(null);
      setTestingById({});
      setTestResultsById({});
      return;
    }

    const controller = new AbortController();
    setLoading(true);
    setError(null);
    setSavedMessage(null);
    setClearKeys({});
    setRevealedSecrets({});
    setTestingById({});
    setTestResultsById({});

    fetchGroupSettings(groupId, controller.signal)
      .then((res) => {
        if (controller.signal.aborted || sessionId !== sessionIdRef.current) return;
        setData(res);
        const initial: Record<string, DraftSettingValue> = {};
        for (const f of res.fields) {
          initial[f.key] = toDraftValue(f);
        }
        setDraftValues(initial);
        setLoading(false);
      })
      .catch((err: unknown) => {
        if (controller.signal.aborted || sessionId !== sessionIdRef.current) return;
        setError(err instanceof Error ? err.message : 'Ошибка загрузки настроек блока');
        setLoading(false);
      });

    return () => {
      controller.abort();
      saveAbortRef.current?.abort();
      saveAbortRef.current = null;
      for (const ctrl of testAbortsRef.current.values()) {
        ctrl.abort();
      }
      testAbortsRef.current.clear();
    };
  }, [groupId]);

  const fieldMap = useMemo(() => {
    const map = new Map<string, SettingFieldItem>();
    if (data) {
      for (const f of data.fields) {
        map.set(f.key, f);
      }
    }
    return map;
  }, [data]);

  const sections = useMemo<SettingsSectionGroup[]>(() => {
    if (!data) return [];
    const scheduleBySection = new Map<string, CollectorScheduleSummary>();
    for (const sched of data.schedules ?? []) {
      scheduleBySection.set(sched.section, sched);
    }

    const testsBySection = new Map<string, ConnectionTestSpec[]>();
    for (const ct of data.connection_tests ?? []) {
      const existing = testsBySection.get(ct.section);
      if (existing) {
        existing.push(ct);
      } else {
        testsBySection.set(ct.section, [ct]);
      }
    }

    const list: SettingsSectionGroup[] = [];
    const byKey = new Map<string, SettingsSectionGroup>();

    for (const field of data.fields) {
      const title = field.section || 'Основные настройки';
      let sec = byKey.get(title);
      if (!sec) {
        sec = {
          title,
          url: field.section_url ?? null,
          description: field.section_description ?? null,
          fields: [],
          schedule: scheduleBySection.get(title) ?? null,
          connectionTests: testsBySection.get(title) ?? [],
        };
        byKey.set(title, sec);
        list.push(sec);
      } else {
        if (!sec.url && field.section_url) sec.url = field.section_url;
        if (!sec.description && field.section_description) sec.description = field.section_description;
      }
      sec.fields.push(field);
    }
    return list;
  }, [data]);

  const clearSectionTestResults = (fieldKey: string) => {
    if (!data?.connection_tests?.length) return;
    const field = fieldMap.get(fieldKey);
    const secTitle = field?.section || 'Основные настройки';
    const affectedIds = data.connection_tests
      .filter((ct) => ct.section === secTitle)
      .map((ct) => ct.id);
    if (affectedIds.length === 0) return;

    setTestResultsById((prev) => {
      let changed = false;
      const next = { ...prev };
      for (const id of affectedIds) {
        if (id in next) {
          delete next[id];
          changed = true;
        }
      }
      return changed ? next : prev;
    });
  };

  const handleFieldChange = (key: string, val: DraftSettingValue) => {
    setDraftValues((prev) => ({ ...prev, [key]: val }));
    setClearKeys((prev) => {
      if (!prev[key]) return prev;
      const next = { ...prev };
      delete next[key];
      return next;
    });
    clearSectionTestResults(key);
    setSavedMessage(null);
  };

  const handleListRowAdd = (field: SettingFieldItem) => {
    const newRow: SettingListRow = {};
    for (const col of field.list_columns ?? []) {
      newRow[col.key] = col.default ?? (col.type === 'select' ? (col.options?.[0]?.value ?? '') : '');
    }
    const prev = Array.isArray(draftValues[field.key])
      ? (draftValues[field.key] as SettingListRow[])
      : [];
    handleFieldChange(field.key, [...prev, newRow]);
  };

  const handleListCellChange = (
    fieldKey: string,
    rowIdx: number,
    colKey: string,
    val: string,
  ) => {
    const prev = Array.isArray(draftValues[fieldKey])
      ? (draftValues[fieldKey] as SettingListRow[])
      : [];
    const next = prev.map((row, idx) => (idx === rowIdx ? { ...row, [colKey]: val } : row));
    handleFieldChange(fieldKey, next);
  };

  const handleListRowRemove = (fieldKey: string, rowIdx: number) => {
    const prev = Array.isArray(draftValues[fieldKey])
      ? (draftValues[fieldKey] as SettingListRow[])
      : [];
    handleFieldChange(
      fieldKey,
      prev.filter((_, idx) => idx !== rowIdx),
    );
  };

  const handleMarkClearSecret = (key: string) => {
    setDraftValues((prev) => ({ ...prev, [key]: '' }));
    setClearKeys((prev) => ({ ...prev, [key]: true }));
    clearSectionTestResults(key);
    setSavedMessage(null);
  };

  const handleTestConnection = async (testSpec: ConnectionTestSpec) => {
    if (!groupId || testingById[testSpec.id]) return;

    const sessionId = sessionIdRef.current;
    testAbortsRef.current.get(testSpec.id)?.abort();
    const controller = new AbortController();
    testAbortsRef.current.set(testSpec.id, controller);

    setTestingById((prev) => ({ ...prev, [testSpec.id]: true }));
    setError(null);
    try {
      const clearList = Object.entries(clearKeys)
        .filter(([, flag]) => flag)
        .map(([k]) => k);

      const res = await testGroupConnection(
        groupId,
        testSpec.id,
        {
          values: draftValues,
          clear_keys: clearList,
        },
        controller.signal,
      );
      if (controller.signal.aborted || sessionId !== sessionIdRef.current) return;
      setTestResultsById((prev) => ({ ...prev, [testSpec.id]: res }));
    } catch (err: unknown) {
      if (controller.signal.aborted || sessionId !== sessionIdRef.current) return;
      setTestResultsById((prev) => ({
        ...prev,
        [testSpec.id]: {
          test_id: testSpec.id,
          section: testSpec.section,
          ok: false,
          message: err instanceof Error ? err.message : 'Ошибка проверки подключения',
          duration_ms: 0,
          details: {},
        },
      }));
    } finally {
      if (testAbortsRef.current.get(testSpec.id) === controller) {
        testAbortsRef.current.delete(testSpec.id);
      }
      if (sessionId === sessionIdRef.current) {
        setTestingById((prev) => ({ ...prev, [testSpec.id]: false }));
      }
    }
  };

  const handleClose = () => {
    const dialog = dialogRef.current;
    if (dialog && dialog.open) {
      dialog.returnValue = '';
      dialog.close();
    } else {
      onClose();
    }
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!groupId || !data || saving) return;

    const sessionId = sessionIdRef.current;
    saveAbortRef.current?.abort();
    const controller = new AbortController();
    saveAbortRef.current = controller;

    setSaving(true);
    setError(null);
    setSavedMessage(null);

    try {
      const clearList = Object.entries(clearKeys)
        .filter(([, flag]) => flag)
        .map(([k]) => k);

      // Submit only currently visible fields so hidden stale drafts (e.g. from another schedule mode)
      // cannot trigger validation errors or overwrite unrelated settings.
      const visibleValues: Record<string, DraftSettingValue> = {};
      for (const field of data.fields) {
        if (isFieldVisible(field, draftValues, fieldMap) && field.key in draftValues) {
          visibleValues[field.key] = draftValues[field.key];
        }
      }

      const updated = await saveGroupSettings(
        groupId,
        {
          values: visibleValues,
          clear_keys: clearList,
        },
        controller.signal,
      );
      if (controller.signal.aborted || sessionId !== sessionIdRef.current) return;

      setData(updated);
      const nextDraft: Record<string, DraftSettingValue> = {};
      for (const f of updated.fields) {
        nextDraft[f.key] = toDraftValue(f);
      }
      setDraftValues(nextDraft);
      setClearKeys({});
      setRevealedSecrets({});
      setSavedMessage('Сохранено');
    } catch (err: unknown) {
      if (controller.signal.aborted || sessionId !== sessionIdRef.current) return;
      setError(err instanceof Error ? err.message : 'Ошибка сохранения настроек');
    } finally {
      if (saveAbortRef.current === controller) {
        saveAbortRef.current = null;
      }
      if (sessionId === sessionIdRef.current) {
        setSaving(false);
      }
    }
  };

  const renderField = (field: SettingFieldItem) => {
    const inputId = `setting-${groupId ?? 'modal'}-${field.key}`;
    const isMarkedClear = Boolean(clearKeys[field.key]);
    const isSecretSaved = field.secret && field.has_value && !isMarkedClear;
    const isRevealed = Boolean(revealedSecrets[field.key]);
    const updatedStr = formatDateTime(field.updated_at);

    if (field.type === 'items_list') {
      const cols = field.list_columns ?? [];
      const rows = Array.isArray(draftValues[field.key])
        ? (draftValues[field.key] as SettingListRow[])
        : [];
      const gridTemplate = `${cols.map((c) => c.width || '1fr').join(' ')} 28px`;

      return (
        <div key={field.key} className="oss-settings-field oss-settings-field-list">
          <div className="oss-settings-label-row">
            <span className="oss-settings-label">
              {field.label}
              {field.required && <span className="oss-settings-req">*</span>}
            </span>
            <div className="oss-settings-label-meta">
              <span className="oss-settings-updated">Всего: {rows.length}</span>
            </div>
          </div>

          {rows.length === 0 ? (
            <div className="oss-settings-list-empty">
              {field.empty_list_text ?? 'Список пуст. Нажмите «Добавить», чтобы создать первую запись.'}
            </div>
          ) : (
            <div className="oss-settings-list-table">
              <div
                className="oss-settings-list-head"
                style={{ gridTemplateColumns: gridTemplate }}
              >
                {cols.map((col) => (
                  <span key={col.key} className="oss-settings-list-col-label">
                    {col.label}
                    {col.required && <span className="oss-settings-req">*</span>}
                  </span>
                ))}
                <span />
              </div>
              {rows.map((row, rowIdx) => (
                <div
                  key={`${field.key}-${rowIdx}`}
                  className="oss-settings-list-row"
                  style={{ gridTemplateColumns: gridTemplate }}
                >
                  {cols.map((col) =>
                    col.type === 'select' ? (
                      <select
                        key={col.key}
                        className="oss-settings-select oss-settings-list-control"
                        aria-label={`${col.label} (${rowIdx + 1})`}
                        value={row[col.key] ?? col.default ?? ''}
                        onChange={(e) =>
                          handleListCellChange(field.key, rowIdx, col.key, e.target.value)
                        }
                      >
                        {(col.options ?? []).map((opt) => (
                          <option key={opt.value} value={opt.value}>
                            {opt.label}
                          </option>
                        ))}
                      </select>
                    ) : (
                      <input
                        key={col.key}
                        type="text"
                        className="oss-settings-input oss-settings-list-control"
                        aria-label={`${col.label} (${rowIdx + 1})`}
                        autoComplete="off"
                        value={row[col.key] ?? ''}
                        placeholder={col.placeholder ?? undefined}
                        onChange={(e) =>
                          handleListCellChange(field.key, rowIdx, col.key, e.target.value)
                        }
                      />
                    ),
                  )}
                  <button
                    type="button"
                    className="oss-settings-list-del"
                    onClick={() => handleListRowRemove(field.key, rowIdx)}
                    title="Удалить строку"
                    aria-label={`Удалить строку ${rowIdx + 1}`}
                  >
                    ×
                  </button>
                </div>
              ))}
            </div>
          )}

          <div className="oss-settings-list-actions">
            <button
              type="button"
              className="oss-btn"
              onClick={() => handleListRowAdd(field)}
            >
              + {field.add_button_label ?? 'Добавить'}
            </button>
          </div>

          {field.description && <div className="oss-settings-hint">{field.description}</div>}
        </div>
      );
    }

    if (field.type === 'boolean') {
      return (
        <div key={field.key} className="oss-settings-field oss-settings-field-check">
          <label htmlFor={inputId} className="oss-settings-checkbox-label">
            <input
              id={inputId}
              type="checkbox"
              checked={Boolean(draftValues[field.key])}
              onChange={(e) => handleFieldChange(field.key, e.target.checked)}
            />
            <span>{field.label}</span>
          </label>
          {field.description && <div className="oss-settings-hint">{field.description}</div>}
        </div>
      );
    }

    return (
      <div key={field.key} className="oss-settings-field">
        <div className="oss-settings-label-row">
          <label htmlFor={inputId} className="oss-settings-label">
            {field.label}
            {field.required && <span className="oss-settings-req">*</span>}
          </label>
          <div className="oss-settings-label-meta">
            {isSecretSaved && <span className="oss-settings-badge is-saved">Сохранено</span>}
            {isMarkedClear && <span className="oss-settings-badge is-clearing">Будет очищено</span>}
            {updatedStr && !isMarkedClear && field.layout !== 'grid_cell' && (
              <span className="oss-settings-updated">обн. {updatedStr}</span>
            )}
          </div>
        </div>

        {field.type === 'select' ? (
          <select
            id={inputId}
            className="oss-settings-select"
            value={String(draftValues[field.key] ?? field.default ?? '')}
            onChange={(e) => handleFieldChange(field.key, e.target.value)}
          >
            {(field.options ?? []).map((opt) => (
              <option key={opt.value} value={opt.value}>
                {opt.label}
              </option>
            ))}
          </select>
        ) : field.type === 'time' ? (
          <input
            id={inputId}
            type="time"
            className="oss-settings-input oss-settings-time"
            value={String(draftValues[field.key] ?? field.default ?? '03:00')}
            onChange={(e) => handleFieldChange(field.key, e.target.value)}
          />
        ) : field.type === 'textarea' && field.secret ? (
          <div className="oss-settings-secret-textarea-row">
            <textarea
              id={inputId}
              className="oss-settings-textarea oss-settings-textarea-mono"
              rows={4}
              spellCheck={false}
              autoComplete="off"
              value={String(draftValues[field.key] ?? '')}
              placeholder={
                isSecretSaved
                  ? '•••••••• (сохранено — оставьте пустым, чтобы не менять)'
                  : (field.placeholder ?? undefined)
              }
              onChange={(e) => handleFieldChange(field.key, e.target.value)}
            />
            {isSecretSaved && (
              <button
                type="button"
                className="oss-btn oss-settings-secret-clear-btn"
                onClick={() => handleMarkClearSecret(field.key)}
                title="Удалить сохранённое значение при сохранении"
              >
                Очистить
              </button>
            )}
          </div>
        ) : field.type === 'textarea' ? (
          <textarea
            id={inputId}
            className="oss-settings-textarea"
            rows={3}
            value={String(draftValues[field.key] ?? '')}
            placeholder={field.placeholder ?? undefined}
            onChange={(e) => handleFieldChange(field.key, e.target.value)}
          />
        ) : field.secret ? (
          <div className="oss-settings-secret-row">
            <div className="oss-settings-input-wrap">
              <input
                id={inputId}
                type={isRevealed ? 'text' : 'password'}
                className="oss-settings-input has-trailing-btn"
                autoComplete="new-password"
                value={String(draftValues[field.key] ?? '')}
                placeholder={
                  isSecretSaved
                    ? '•••••••• (оставьте пустым, чтобы не менять)'
                    : (field.placeholder ?? '')
                }
                onChange={(e) => handleFieldChange(field.key, e.target.value)}
              />
              <button
                type="button"
                className="oss-settings-eye-btn"
                onClick={() =>
                  setRevealedSecrets((prev) => ({ ...prev, [field.key]: !prev[field.key] }))
                }
                title={isRevealed ? 'Скрыть значение' : 'Показать значение'}
                aria-label={isRevealed ? 'Скрыть значение' : 'Показать значение'}
              >
                <EyeIcon size={13} off={isRevealed} />
              </button>
            </div>
            {isSecretSaved && (
              <button
                type="button"
                className="oss-btn"
                onClick={() => handleMarkClearSecret(field.key)}
                title="Удалить сохранённое значение при сохранении"
              >
                Очистить
              </button>
            )}
          </div>
        ) : (
          <input
            id={inputId}
            type={field.type === 'number' ? 'number' : field.type === 'url' ? 'url' : 'text'}
            className="oss-settings-input"
            autoComplete={field.key.includes('login') ? 'username' : 'off'}
            min={field.min_value ?? undefined}
            max={field.max_value ?? undefined}
            step={field.step ?? undefined}
            value={String(draftValues[field.key] ?? '')}
            placeholder={field.placeholder ?? undefined}
            onChange={(e) => handleFieldChange(field.key, e.target.value)}
          />
        )}

        {field.description && <div className="oss-settings-hint">{field.description}</div>}
      </div>
    );
  };

  const hasListField = useMemo(
    () => Boolean(data?.fields.some((f) => f.type === 'items_list')),
    [data],
  );

  return (
    <dialog
      ref={dialogRef}
      className={`oss-settings-dialog${hasListField ? ' has-wide-list' : ''}`}
      aria-labelledby={titleId}
      onClose={() => {
        if (dialogRef.current) {
          dialogRef.current.returnValue = '';
        }
        onClose();
      }}
      {...({ closedby: 'any' } as Record<string, string>)}
    >
      <div className="oss-dialog-header">
        <div className="oss-dialog-title-wrap">
          <span className="oss-settings-title-icon">
            <GearIcon size={14} />
          </span>
          <h1 id={titleId} className="oss-dialog-title">
            Настройки{data ? ` — ${data.group_title}` : ''}
          </h1>
          {savedMessage && <span className="oss-settings-saved-pill">{savedMessage}</span>}
        </div>
        <button
          type="button"
          className="oss-popover-close oss-dialog-close-btn"
          onClick={handleClose}
          title="Закрыть (Esc)"
          aria-label="Закрыть настройки"
        >
          ×
        </button>
      </div>

      {error && <div className="oss-banner-error oss-inline-error">{error}</div>}

      <div className="oss-dialog-body">
        {loading ? (
          <div className="oss-table-status">Загрузка настроек...</div>
        ) : !data ? (
          <div className="oss-table-status">Не удалось загрузить настройки блока</div>
        ) : data.fields.length === 0 ? (
          <div className="oss-settings-card">
            <div className="oss-settings-empty">
              Для блока данных «{data.group_title}» настраиваемые параметры пока не заданы.
            </div>
          </div>
        ) : (
          <form id={formId} className="oss-settings-form" onSubmit={handleSubmit}>
            {data.description && <p className="oss-settings-lead">{data.description}</p>}

            {sections.map((sec) => {
              const visibleFields = sec.fields.filter((f) => isFieldVisible(f, draftValues, fieldMap));
              const inlineCheckboxes = visibleFields.filter((f) => f.layout === 'checkbox_inline');
              const gridFields = visibleFields.filter((f) => f.layout === 'grid_cell');
              const regularFields = visibleFields.filter(
                (f) => f.layout !== 'checkbox_inline' && f.layout !== 'grid_cell',
              );

              return (
                <section key={sec.title} className="oss-settings-card">
                  <div className="oss-settings-card-header">
                    <div className="oss-settings-card-title-row">
                      <h2 className="oss-settings-card-title">{sec.title}</h2>
                      {sec.url && (
                        <a
                          href={sec.url}
                          target="_blank"
                          rel="noopener noreferrer"
                          className="oss-settings-link"
                        >
                          {sec.url}
                        </a>
                      )}
                    </div>
                    {sec.description && <p className="oss-settings-card-desc">{sec.description}</p>}
                  </div>

                  <div className="oss-settings-fields">
                    {regularFields.map((field) => renderField(field))}

                    {inlineCheckboxes.length > 0 && (
                      <div className="oss-settings-check-row">
                        {inlineCheckboxes.map((field) => renderField(field))}
                      </div>
                    )}

                    {gridFields.length > 0 && (
                      <div className="oss-settings-grid">
                        {gridFields.map((field) => renderField(field))}
                      </div>
                    )}

                    {sec.schedule && (
                      <div className="oss-schedule-meta">
                        <span>
                          {sec.schedule.enabled && sec.schedule.next_run_at ? (
                            <>
                              Следующий запуск:{' '}
                              <strong>
                                {formatDateTime(
                                  sec.schedule.next_run_at,
                                  sec.schedule.mode === 'daily' ? sec.schedule.timezone : undefined,
                                )}
                              </strong>
                              {sec.schedule.mode === 'daily' ? ` (${sec.schedule.timezone})` : ''}
                            </>
                          ) : (
                            'Автозагрузка по расписанию отключена'
                          )}
                        </span>
                        {sec.schedule.last_synced_at && (
                          <span className="oss-schedule-last">
                            Последнее обн.: {formatDateTime(sec.schedule.last_synced_at)}
                          </span>
                        )}
                      </div>
                    )}

                    {sec.connectionTests.length > 0 && (
                      <div className="oss-conn-test-list">
                        {sec.connectionTests.map((ct) => {
                          const isTesting = Boolean(testingById[ct.id]);
                          const testResult = testResultsById[ct.id];
                          return (
                            <div key={ct.id} className="oss-conn-test-row">
                              <div className="oss-conn-test-controls">
                                <button
                                  type="button"
                                  className="oss-btn"
                                  disabled={isTesting || saving}
                                  onClick={() => void handleTestConnection(ct)}
                                  title={ct.description ?? undefined}
                                >
                                  {isTesting ? 'Проверка...' : ct.label}
                                </button>
                                {!testResult && ct.description && (
                                  <span className="oss-conn-test-hint">{ct.description}</span>
                                )}
                                {testResult && (
                                  <div
                                    className={`oss-conn-test-result ${testResult.ok ? 'is-ok' : 'is-error'}`}
                                    role="status"
                                    aria-live="polite"
                                  >
                                    <span className="oss-conn-test-badge">
                                      {testResult.ok ? 'Связь OK' : 'Ошибка'}
                                      {testResult.duration_ms > 0 ? ` · ${testResult.duration_ms} мс` : ''}
                                    </span>
                                    <span className="oss-conn-test-msg">{testResult.message}</span>
                                  </div>
                                )}
                              </div>
                            </div>
                          );
                        })}
                      </div>
                    )}
                  </div>
                </section>
              );
            })}
          </form>
        )}
      </div>

      <div className="oss-dialog-footer">
        <button type="button" className="oss-btn" onClick={handleClose}>
          Закрыть
        </button>
        {data && data.fields.length > 0 && (
          <button type="submit" form={formId} className="oss-btn oss-btn-primary" disabled={saving}>
            {saving ? 'Сохранение...' : 'Сохранить'}
          </button>
        )}
      </div>
    </dialog>
  );
};
